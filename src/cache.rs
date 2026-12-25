use crate::database::{self, Database, Value};
use serde::{de::DeserializeOwned, Serialize};
use std::time::{Duration, SystemTime, SystemTimeError, UNIX_EPOCH};
use thiserror::Error;

const CACHE_TABLE: &str = "CREATE TABLE IF NOT EXISTS nyx_cache (
    cache_key TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    expires BIGINT NOT NULL
)";
const RATE_TABLE: &str = "CREATE TABLE IF NOT EXISTS nyx_rate_limits (
    rate_key TEXT PRIMARY KEY,
    hits BIGINT NOT NULL,
    expires BIGINT NOT NULL
)";

#[derive(Debug, Error)]
pub enum StoreError {
    #[error("rate limit must be positive and period must be at least one second")]
    InvalidRateLimit,
    #[error(transparent)]
    Clock(#[from] SystemTimeError),
    #[error(transparent)]
    Database(#[from] sqlx::Error),
    #[error(transparent)]
    Json(#[from] serde_json::Error),
}

#[derive(Clone)]
pub struct CacheStore {
    database: Database,
}

impl CacheStore {
    pub async fn new(database: Database) -> Result<Self, StoreError> {
        database.execute(CACHE_TABLE, &[]).await?;
        Ok(Self { database })
    }

    pub async fn get<T: DeserializeOwned>(&self, key: &str) -> Result<Option<T>, StoreError> {
        let now = unix_timestamp()?;
        let row = self
            .database
            .fetch_optional(
                "SELECT data FROM nyx_cache WHERE cache_key = ? AND expires > ?",
                &[Value::Text(key.to_string()), Value::Integer(now)],
            )
            .await?;
        let Some(row) = row else {
            return Ok(None);
        };
        Ok(Some(serde_json::from_str(&database::text(&row, "data")?)?))
    }

    pub async fn set<T: Serialize>(
        &self,
        key: &str,
        value: &T,
        ttl: Duration,
    ) -> Result<(), StoreError> {
        let now = unix_timestamp()?;
        let ttl = i64::try_from(ttl.as_secs()).unwrap_or(i64::MAX);
        let expires = now.saturating_add(ttl);
        self.database
            .execute(
                "INSERT INTO nyx_cache (cache_key, data, expires) VALUES (?, ?, ?)
                 ON CONFLICT(cache_key) DO UPDATE SET data = excluded.data, expires = excluded.expires",
                &[
                    Value::Text(key.to_string()),
                    Value::Text(serde_json::to_string(value)?),
                    Value::Integer(expires),
                ],
            )
            .await?;
        Ok(())
    }

    pub async fn remove(&self, key: &str) -> Result<bool, StoreError> {
        Ok(self
            .database
            .execute(
                "DELETE FROM nyx_cache WHERE cache_key = ?",
                &[Value::Text(key.to_string())],
            )
            .await?
            > 0)
    }
}

#[derive(Clone)]
pub struct RateLimiter {
    database: Database,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct LimitResult {
    pub allowed: bool,
    pub remaining: u64,
    pub retry_after: Duration,
}

impl RateLimiter {
    pub async fn new(database: Database) -> Result<Self, StoreError> {
        database.execute(RATE_TABLE, &[]).await?;
        Ok(Self { database })
    }

    pub async fn check(
        &self,
        key: &str,
        limit: u64,
        period: Duration,
    ) -> Result<LimitResult, StoreError> {
        if limit == 0 || period.as_secs() == 0 {
            return Err(StoreError::InvalidRateLimit);
        }
        let now = unix_timestamp()?;
        let expires = now.saturating_add(i64::try_from(period.as_secs()).unwrap_or(i64::MAX));
        let row = self
            .database
            .fetch_optional(
                "INSERT INTO nyx_rate_limits (rate_key, hits, expires) VALUES (?, 1, ?)
                 ON CONFLICT(rate_key) DO UPDATE SET
                    hits = CASE WHEN nyx_rate_limits.expires <= ? THEN 1 ELSE nyx_rate_limits.hits + 1 END,
                    expires = CASE WHEN nyx_rate_limits.expires <= ? THEN ? ELSE nyx_rate_limits.expires END
                 RETURNING hits, expires",
                &[
                    Value::Text(key.to_string()),
                    Value::Integer(expires),
                    Value::Integer(now),
                    Value::Integer(now),
                    Value::Integer(expires),
                ],
            )
            .await?
            .ok_or_else(|| {
                sqlx::Error::Protocol("rate limit update returned no row".to_string())
            })?;
        let hits = database::integer(&row, "hits")? as u64;
        let expires = database::integer(&row, "expires")?;
        Ok(LimitResult {
            allowed: hits <= limit,
            remaining: limit.saturating_sub(hits),
            retry_after: if hits > limit {
                Duration::from_secs(expires.saturating_sub(now).max(0) as u64)
            } else {
                Duration::ZERO
            },
        })
    }
}

fn unix_timestamp() -> Result<i64, StoreError> {
    i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())
        .map_err(|_| StoreError::InvalidRateLimit)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn cache_stores_json_and_removes_expired_values() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let cache = CacheStore::new(database).await.unwrap();
        cache
            .set("feed", &vec!["one", "two"], Duration::from_secs(60))
            .await
            .unwrap();
        assert_eq!(
            cache.get::<Vec<String>>("feed").await.unwrap(),
            Some(vec!["one".to_string(), "two".to_string()])
        );
        cache.set("expired", &true, Duration::ZERO).await.unwrap();
        assert_eq!(cache.get::<bool>("expired").await.unwrap(), None);
        assert!(cache.remove("feed").await.unwrap());
    }

    #[tokio::test]
    async fn rate_limits_are_atomic_and_keyed_independently() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let limiter = RateLimiter::new(database).await.unwrap();
        for _ in 0..3 {
            assert!(
                limiter
                    .check("login:ada", 3, Duration::from_secs(60))
                    .await
                    .unwrap()
                    .allowed
            );
        }
        let limited = limiter
            .check("login:ada", 3, Duration::from_secs(60))
            .await
            .unwrap();
        assert!(!limited.allowed);
        assert_eq!(limited.remaining, 0);
        assert!(!limited.retry_after.is_zero());
        assert!(
            limiter
                .check("login:other", 3, Duration::from_secs(60))
                .await
                .unwrap()
                .allowed
        );
    }
}
