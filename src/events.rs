use crate::database::{self, Database, DatabaseKind, Value};
use axum::response::sse::{Event, Sse};
use futures_util::{Stream, StreamExt};
use serde::{Deserialize, Serialize};
use std::time::{Duration, SystemTime, SystemTimeError, UNIX_EPOCH};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum EventBusError {
    #[error("event channel must be 1-200 UTF-8 bytes")]
    InvalidChannel,
    #[error(transparent)]
    Clock(#[from] SystemTimeError),
    #[error(transparent)]
    Database(#[from] sqlx::Error),
    #[error(transparent)]
    Json(#[from] serde_json::Error),
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct BusEvent {
    pub id: i64,
    pub channel: String,
    pub data: serde_json::Value,
    pub created: i64,
}

#[derive(Clone)]
pub struct EventBus {
    database: Database,
}

impl EventBus {
    pub async fn new(database: Database) -> Result<Self, EventBusError> {
        let id_type = match database.kind() {
            DatabaseKind::Sqlite => "INTEGER PRIMARY KEY AUTOINCREMENT",
            DatabaseKind::Postgres => "BIGSERIAL PRIMARY KEY",
        };
        let statement = format!(
            "CREATE TABLE IF NOT EXISTS nyx_events (
                id {id_type},
                channel TEXT NOT NULL,
                data TEXT NOT NULL,
                created BIGINT NOT NULL
            )"
        );
        database.execute(&statement, &[]).await?;
        Ok(Self { database })
    }

    pub async fn publish<T: Serialize>(
        &self,
        channel: &str,
        value: &T,
    ) -> Result<i64, EventBusError> {
        validate_channel(channel)?;
        let row = self
            .database
            .fetch_optional(
                "INSERT INTO nyx_events (channel, data, created) VALUES (?, ?, ?) RETURNING id",
                &[
                    Value::Text(channel.to_string()),
                    Value::Text(serde_json::to_string(value)?),
                    Value::Integer(unix_timestamp()?),
                ],
            )
            .await?
            .ok_or_else(|| sqlx::Error::Protocol("event insert returned no row".to_string()))?;
        Ok(database::integer(&row, "id")?)
    }

    pub fn subscribe(
        &self,
        channel: impl Into<String>,
        after_id: i64,
    ) -> impl Stream<Item = Result<BusEvent, EventBusError>> + Send + 'static {
        event_stream(self.database.clone(), channel.into(), after_id)
    }

    pub fn sse(
        &self,
        channel: impl Into<String>,
        after_id: i64,
    ) -> Sse<impl Stream<Item = Result<Event, EventBusError>> + Send + 'static> {
        let stream = self.subscribe(channel, after_id).map(|event| {
            event.map(|event| {
                Event::default()
                    .id(event.id.to_string())
                    .event(event.channel)
                    .data(event.data.to_string())
            })
        });
        Sse::new(stream)
    }
}

fn event_stream(
    database_pool: Database,
    channel: String,
    after_id: i64,
) -> impl Stream<Item = Result<BusEvent, EventBusError>> + Send + 'static {
    async_stream::try_stream! {
        validate_channel(&channel)?;
        let mut cursor = after_id;
        loop {
            let rows = database_pool.fetch_all(
                "SELECT id, channel, data, created FROM nyx_events
                 WHERE channel = ? AND id > ? ORDER BY id LIMIT 128",
                &[Value::Text(channel.clone()), Value::Integer(cursor)],
            ).await?;
            if rows.is_empty() {
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
            for row in rows {
                let event = BusEvent {
                    id: database::integer(&row, "id")?,
                    channel: database::text(&row, "channel")?,
                    data: serde_json::from_str(&database::text(&row, "data")?)?,
                    created: database::integer(&row, "created")?,
                };
                cursor = event.id;
                yield event;
            }
        }
    }
}

fn validate_channel(channel: &str) -> Result<(), EventBusError> {
    if channel.is_empty() || channel.len() > 200 || channel.contains(['\r', '\n', '\0']) {
        return Err(EventBusError::InvalidChannel);
    }
    Ok(())
}

fn unix_timestamp() -> Result<i64, EventBusError> {
    i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())
        .map_err(|_| EventBusError::InvalidChannel)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn database_event_stream_reaches_subscribers() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let bus = EventBus::new(database).await.unwrap();
        let mut events = Box::pin(bus.subscribe("post:7", 0));
        bus.publish("post:7", &serde_json::json!({"body": "hello"}))
            .await
            .unwrap();
        let event = tokio::time::timeout(Duration::from_secs(1), events.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(event.channel, "post:7");
        assert_eq!(event.data["body"], "hello");
    }
}
