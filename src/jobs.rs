use crate::database::{self, Database, DatabaseKind, Value};
use serde::{Deserialize, Serialize};
use std::{
    collections::HashMap,
    future::Future,
    pin::Pin,
    sync::Arc,
    time::{Duration, SystemTime, SystemTimeError, UNIX_EPOCH},
};
use thiserror::Error;
use tokio::sync::watch;

#[derive(Debug, Error)]
pub enum JobError {
    #[error("job name must be 1-100 ASCII letters, digits, underscores, or hyphens")]
    InvalidName,
    #[error("maximum attempts must be greater than zero")]
    InvalidAttempts,
    #[error("worker lease must be at least one second")]
    InvalidLease,
    #[error(transparent)]
    Clock(#[from] SystemTimeError),
    #[error(transparent)]
    Database(#[from] sqlx::Error),
    #[error(transparent)]
    Json(#[from] serde_json::Error),
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Job {
    pub id: i64,
    pub name: String,
    pub payload: serde_json::Value,
    pub attempts: u32,
    pub max_attempts: u32,
}

pub type JobHandler = Arc<
    dyn Fn(serde_json::Value) -> Pin<Box<dyn Future<Output = Result<(), String>> + Send>>
        + Send
        + Sync,
>;

#[derive(Clone)]
pub struct JobQueue {
    database: Database,
}

impl JobQueue {
    pub async fn new(database: Database) -> Result<Self, JobError> {
        let id_type = match database.kind() {
            DatabaseKind::Sqlite => "INTEGER PRIMARY KEY AUTOINCREMENT",
            DatabaseKind::Postgres => "BIGSERIAL PRIMARY KEY",
        };
        let statement = format!(
            "CREATE TABLE IF NOT EXISTS nyx_jobs (
                id {id_type},
                name TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts BIGINT NOT NULL,
                max_attempts BIGINT NOT NULL,
                available_at BIGINT NOT NULL,
                lease_until BIGINT,
                claimed_by TEXT,
                last_error TEXT
            )"
        );
        database.execute(&statement, &[]).await?;
        Ok(Self { database })
    }

    pub async fn enqueue<T: Serialize>(
        &self,
        name: &str,
        payload: &T,
        max_attempts: u32,
    ) -> Result<i64, JobError> {
        if !valid_name(name) {
            return Err(JobError::InvalidName);
        }
        if max_attempts == 0 {
            return Err(JobError::InvalidAttempts);
        }
        let row = self
            .database
            .fetch_optional(
                "INSERT INTO nyx_jobs
                 (name, payload, status, attempts, max_attempts, available_at)
                 VALUES (?, ?, 'pending', 0, ?, ?) RETURNING id",
                &[
                    Value::Text(name.to_string()),
                    Value::Text(serde_json::to_string(payload)?),
                    Value::Integer(i64::from(max_attempts)),
                    Value::Integer(unix_timestamp()?),
                ],
            )
            .await?
            .ok_or_else(|| sqlx::Error::Protocol("job insert returned no row".to_string()))?;
        Ok(database::integer(&row, "id")?)
    }

    pub async fn claim(&self, worker_id: &str, lease: Duration) -> Result<Option<Job>, JobError> {
        if lease.as_secs() == 0 {
            return Err(JobError::InvalidLease);
        }
        let now = unix_timestamp()?;
        let lease = now.saturating_add(i64::try_from(lease.as_secs()).unwrap_or(i64::MAX));
        let statement = match self.database.kind() {
            DatabaseKind::Sqlite => {
                "UPDATE nyx_jobs
                 SET status = 'running', claimed_by = ?, lease_until = ?, attempts = attempts + 1
                 WHERE id = (
                    SELECT id FROM nyx_jobs
                    WHERE (status = 'pending' AND available_at <= ?)
                       OR (status = 'running' AND lease_until <= ?)
                    ORDER BY id LIMIT 1
                 )
                 RETURNING id, name, payload, attempts, max_attempts"
            }
            DatabaseKind::Postgres => {
                "WITH candidate AS (
                    SELECT id FROM nyx_jobs
                    WHERE (status = 'pending' AND available_at <= ?)
                       OR (status = 'running' AND lease_until <= ?)
                    ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
                 )
                 UPDATE nyx_jobs AS job
                 SET status = 'running', claimed_by = ?, lease_until = ?, attempts = attempts + 1
                 FROM candidate
                 WHERE job.id = candidate.id
                 RETURNING job.id, job.name, job.payload, job.attempts, job.max_attempts"
            }
        };
        let values = match self.database.kind() {
            DatabaseKind::Sqlite => vec![
                Value::Text(worker_id.to_string()),
                Value::Integer(lease),
                Value::Integer(now),
                Value::Integer(now),
            ],
            DatabaseKind::Postgres => vec![
                Value::Integer(now),
                Value::Integer(now),
                Value::Text(worker_id.to_string()),
                Value::Integer(lease),
            ],
        };
        let row = self.database.fetch_optional(statement, &values).await?;
        row.map(|row| {
            Ok(Job {
                id: database::integer(&row, "id")?,
                name: database::text(&row, "name")?,
                payload: serde_json::from_str(&database::text(&row, "payload")?)?,
                attempts: database::integer(&row, "attempts")? as u32,
                max_attempts: database::integer(&row, "max_attempts")? as u32,
            })
        })
        .transpose()
    }

    pub async fn complete(&self, job_id: i64, worker_id: &str) -> Result<bool, JobError> {
        Ok(self
            .database
            .execute(
                "DELETE FROM nyx_jobs WHERE id = ? AND status = 'running' AND claimed_by = ?",
                &[Value::Integer(job_id), Value::Text(worker_id.to_string())],
            )
            .await?
            > 0)
    }

    pub async fn fail(
        &self,
        job: &Job,
        worker_id: &str,
        error: &str,
        retry_after: Duration,
    ) -> Result<bool, JobError> {
        let now = unix_timestamp()?;
        let retry = i64::try_from(retry_after.as_secs()).unwrap_or(i64::MAX);
        let expires = now.saturating_add(retry);
        let error = error.chars().take(2000).collect::<String>();
        Ok(self
            .database
            .execute(
                "UPDATE nyx_jobs
                 SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'pending' END,
                     last_error = ?, available_at = ?, lease_until = NULL, claimed_by = NULL
                 WHERE id = ? AND status = 'running' AND claimed_by = ?",
                &[
                    Value::Text(error),
                    Value::Integer(expires),
                    Value::Integer(job.id),
                    Value::Text(worker_id.to_string()),
                ],
            )
            .await?
            > 0)
    }

    pub async fn run_worker(
        &self,
        worker_id: String,
        handlers: HashMap<String, JobHandler>,
        mut shutdown: watch::Receiver<bool>,
    ) -> Result<(), JobError> {
        loop {
            if *shutdown.borrow() {
                return Ok(());
            }
            if let Some(job) = self.claim(&worker_id, Duration::from_secs(60)).await? {
                let result = if let Some(handler) = handlers.get(&job.name) {
                    handler(job.payload.clone()).await
                } else {
                    Err(format!("no handler registered for {}", job.name))
                };
                match result {
                    Ok(()) => {
                        self.complete(job.id, &worker_id).await?;
                    }
                    Err(error) => {
                        let retry =
                            Duration::from_secs(2_u64.saturating_pow(job.attempts).min(300));
                        self.fail(&job, &worker_id, &error, retry).await?;
                    }
                }
            } else {
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_millis(100)) => {}
                    changed = shutdown.changed() => {
                        if changed.is_err() || *shutdown.borrow() {
                            return Ok(());
                        }
                    }
                }
            }
        }
    }
}

pub fn job_handler<F, Fut>(handler: F) -> JobHandler
where
    F: Fn(serde_json::Value) -> Fut + Send + Sync + 'static,
    Fut: Future<Output = Result<(), String>> + Send + 'static,
{
    Arc::new(move |payload| Box::pin(handler(payload)))
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 100
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
}

fn unix_timestamp() -> Result<i64, JobError> {
    i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())
        .map_err(|_| JobError::InvalidAttempts)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};

    #[tokio::test]
    async fn worker_processes_and_removes_jobs() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let queue = JobQueue::new(database).await.unwrap();
        assert!(matches!(
            queue.claim("worker", Duration::ZERO).await,
            Err(JobError::InvalidLease)
        ));
        queue
            .enqueue("write", &serde_json::json!({"text": "hello"}), 3)
            .await
            .unwrap();
        let completed = Arc::new(AtomicBool::new(false));
        let handler_state = completed.clone();
        let handlers = HashMap::from([(
            "write".to_string(),
            job_handler(move |payload| {
                let completed = handler_state.clone();
                async move {
                    assert_eq!(payload["text"], "hello");
                    completed.store(true, Ordering::SeqCst);
                    Ok(())
                }
            }),
        )]);
        let (stop, receiver) = watch::channel(false);
        let worker_queue = queue.clone();
        let worker = tokio::spawn(async move {
            worker_queue
                .run_worker("worker-1".to_string(), handlers, receiver)
                .await
        });
        tokio::time::timeout(Duration::from_secs(2), async {
            while !completed.load(Ordering::SeqCst) {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        stop.send(true).unwrap();
        worker.await.unwrap().unwrap();
        assert!(queue
            .claim("worker-2", Duration::from_secs(1))
            .await
            .unwrap()
            .is_none());
    }
}
