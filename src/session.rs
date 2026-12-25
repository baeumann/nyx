use crate::database::{self, Database, Value};
use axum::{
    body::Body,
    extract::State,
    http::{header, HeaderValue, Request, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    Router,
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use hmac::{Hmac, Mac};
use serde::{de::DeserializeOwned, Serialize};
use serde_json::{Map, Value as JsonValue};
use sha2::Sha256;
use std::{
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, SystemTime, SystemTimeError, UNIX_EPOCH},
};
use thiserror::Error;
use uuid::Uuid;

type HmacSha256 = Hmac<Sha256>;

const SESSION_TABLE: &str = "CREATE TABLE IF NOT EXISTS nyx_sessions (
    id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    expires BIGINT NOT NULL
)";

#[derive(Debug, Error)]
pub enum SessionError {
    #[error("session signing key must be at least 32 bytes")]
    SecretTooShort,
    #[error("session lifetime exceeds the supported range")]
    TtlTooLarge,
    #[error(transparent)]
    Clock(#[from] SystemTimeError),
    #[error(transparent)]
    Database(#[from] sqlx::Error),
    #[error(transparent)]
    Json(#[from] serde_json::Error),
}

#[derive(Debug, Error)]
pub enum SessionAccessError {
    #[error("session state lock was poisoned")]
    LockPoisoned,
    #[error(transparent)]
    Session(#[from] SessionError),
}

#[derive(Clone, Default)]
pub struct SessionContext {
    state: Arc<Mutex<SessionContextState>>,
}

#[derive(Default)]
struct SessionContextState {
    session: Session,
    dirty: bool,
    destroyed: bool,
}

impl SessionContext {
    pub fn get<T: DeserializeOwned>(&self, key: &str) -> Result<Option<T>, SessionAccessError> {
        Ok(self.lock()?.session.get(key)?)
    }

    pub fn set<T: Serialize>(
        &self,
        key: impl Into<String>,
        value: T,
    ) -> Result<(), SessionAccessError> {
        let mut state = self.lock()?;
        state.session.set(key, value)?;
        state.dirty = true;
        state.destroyed = false;
        Ok(())
    }

    pub fn remove(&self, key: &str) -> Result<bool, SessionAccessError> {
        let mut state = self.lock()?;
        let removed = state.session.remove(key).is_some();
        state.dirty |= removed;
        Ok(removed)
    }

    pub fn destroy(&self) -> Result<(), SessionAccessError> {
        let mut state = self.lock()?;
        state.session = Session::new();
        state.dirty = true;
        state.destroyed = true;
        Ok(())
    }

    fn lock(&self) -> Result<MutexGuard<'_, SessionContextState>, SessionAccessError> {
        self.state
            .lock()
            .map_err(|_| SessionAccessError::LockPoisoned)
    }

    fn snapshot(&self) -> Result<(Session, bool, bool), SessionAccessError> {
        let state = self.lock()?;
        Ok((state.session.clone(), state.dirty, state.destroyed))
    }
}

#[derive(Clone, Debug, Default)]
pub struct Session {
    id: Option<String>,
    values: Map<String, JsonValue>,
}

impl Session {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn set<T: Serialize>(
        &mut self,
        key: impl Into<String>,
        value: T,
    ) -> Result<(), SessionError> {
        self.values.insert(key.into(), serde_json::to_value(value)?);
        Ok(())
    }

    pub fn get<T: DeserializeOwned>(&self, key: &str) -> Result<Option<T>, SessionError> {
        self.values
            .get(key)
            .cloned()
            .map(serde_json::from_value)
            .transpose()
            .map_err(SessionError::from)
    }

    pub fn remove(&mut self, key: &str) -> Option<JsonValue> {
        self.values.remove(key)
    }
}

#[derive(Clone)]
pub struct SessionStore {
    database: Database,
    key: Vec<u8>,
    ttl: Duration,
}

#[cfg(debug_assertions)]
/// Generate a random session key for a temporary development run.
pub fn generate_development_secret() -> std::io::Result<[u8; 32]> {
    use rand_core::RngCore;

    let mut secret = [0; 32];
    rand_core::OsRng
        .try_fill_bytes(&mut secret)
        .map_err(|error| std::io::Error::other(error.to_string()))?;
    Ok(secret)
}

impl SessionStore {
    pub async fn new(
        database: Database,
        secret: impl AsRef<[u8]>,
        ttl: Duration,
    ) -> Result<Self, SessionError> {
        let key = secret.as_ref();
        if key.len() < 32 {
            return Err(SessionError::SecretTooShort);
        }
        let ttl_secs = i64::try_from(ttl.as_secs()).map_err(|_| SessionError::TtlTooLarge)?;
        if ttl_secs == 0 {
            return Err(SessionError::TtlTooLarge);
        }
        database.execute(SESSION_TABLE, &[]).await?;
        Ok(Self {
            database,
            key: key.to_vec(),
            ttl,
        })
    }

    pub async fn load(&self, cookie: &str) -> Result<Option<Session>, SessionError> {
        let Some((id, encoded_signature)) = cookie.split_once('.') else {
            return Ok(None);
        };
        let Ok(signature) = URL_SAFE_NO_PAD.decode(encoded_signature) else {
            return Ok(None);
        };
        let mut mac = HmacSha256::new_from_slice(&self.key).expect("HMAC accepts keys of any size");
        mac.update(id.as_bytes());
        if mac.verify_slice(&signature).is_err() {
            return Ok(None);
        }
        let now = unix_timestamp()?;
        let row = self
            .database
            .fetch_optional(
                "SELECT data FROM nyx_sessions WHERE id = ? AND expires > ?",
                &[Value::Text(id.to_string()), Value::Integer(now)],
            )
            .await?;
        let Some(row) = row else {
            return Ok(None);
        };
        let values = serde_json::from_str(&database::text(&row, "data")?)?;
        Ok(Some(Session {
            id: Some(id.to_string()),
            values,
        }))
    }

    pub async fn save(&self, mut session: Session) -> Result<(Session, String), SessionError> {
        let id = session
            .id
            .get_or_insert_with(|| Uuid::new_v4().simple().to_string())
            .clone();
        let now = unix_timestamp()?;
        let ttl = i64::try_from(self.ttl.as_secs()).map_err(|_| SessionError::TtlTooLarge)?;
        let expires = now.checked_add(ttl).ok_or(SessionError::TtlTooLarge)?;
        let data = serde_json::to_string(&session.values)?;
        self.database
            .execute(
                "INSERT INTO nyx_sessions (id, data, expires) VALUES (?, ?, ?)
                 ON CONFLICT(id) DO UPDATE SET data = excluded.data, expires = excluded.expires",
                &[
                    Value::Text(id.clone()),
                    Value::Text(data),
                    Value::Integer(expires),
                ],
            )
            .await?;
        let mut mac = HmacSha256::new_from_slice(&self.key).expect("HMAC accepts keys of any size");
        mac.update(id.as_bytes());
        let signature = URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes());
        Ok((session, format!("{id}.{signature}")))
    }

    pub async fn delete(&self, cookie: &str) -> Result<bool, SessionError> {
        let Some((id, encoded_signature)) = cookie.split_once('.') else {
            return Ok(false);
        };
        let Ok(signature) = URL_SAFE_NO_PAD.decode(encoded_signature) else {
            return Ok(false);
        };
        let mut mac = HmacSha256::new_from_slice(&self.key).expect("HMAC accepts keys of any size");
        mac.update(id.as_bytes());
        if mac.verify_slice(&signature).is_err() {
            return Ok(false);
        }
        Ok(self
            .database
            .execute(
                "DELETE FROM nyx_sessions WHERE id = ?",
                &[Value::Text(id.to_string())],
            )
            .await?
            > 0)
    }

    fn ttl_seconds(&self) -> u64 {
        self.ttl.as_secs()
    }
}

pub fn layer(router: Router, store: SessionStore) -> Router {
    router.layer(middleware::from_fn_with_state(store, session_middleware))
}

async fn session_middleware(
    State(store): State<SessionStore>,
    mut request: Request<Body>,
    next: Next,
) -> Response {
    let cookie_value = request
        .headers()
        .get(header::COOKIE)
        .and_then(|value| value.to_str().ok())
        .and_then(|header| {
            header.split(';').find_map(|part| {
                let (name, value) = part.trim().split_once('=')?;
                (name == "nyx_session").then(|| value.to_string())
            })
        });
    let had_cookie = request.headers().contains_key(header::COOKIE);
    let loaded = match cookie_value.as_deref() {
        Some(cookie) => match store.load(cookie).await {
            Ok(session) => session,
            Err(error) => {
                eprintln!("failed to load Nyx session: {error}");
                return (StatusCode::INTERNAL_SERVER_ERROR, "session storage failed")
                    .into_response();
            }
        },
        None => None,
    };
    let invalid_cookie = had_cookie && cookie_value.is_some() && loaded.is_none();
    let secure_cookie = std::env::var("NYX_COOKIE_SECURE")
        .map(|value| matches!(value.to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
        || std::env::var_os("NYX_TLS_CERT").is_some();
    let context = SessionContext {
        state: Arc::new(Mutex::new(SessionContextState {
            session: loaded.unwrap_or_default(),
            dirty: false,
            destroyed: false,
        })),
    };
    request.extensions_mut().insert(context.clone());
    let mut response = next.run(request).await;
    let (session, dirty, destroyed) = match context.snapshot() {
        Ok(snapshot) => snapshot,
        Err(error) => {
            eprintln!("failed to read Nyx session state: {error}");
            return (StatusCode::INTERNAL_SERVER_ERROR, "session state failed").into_response();
        }
    };

    let cookie = if destroyed {
        if let Some(value) = cookie_value {
            if let Err(error) = store.delete(&value).await {
                eprintln!("failed to delete Nyx session: {error}");
                return (StatusCode::INTERNAL_SERVER_ERROR, "session storage failed")
                    .into_response();
            }
        }
        Some(session_cookie("", 0, secure_cookie))
    } else if dirty {
        match store.save(session).await {
            Ok((_, token)) => Some(session_cookie(&token, store.ttl_seconds(), secure_cookie)),
            Err(error) => {
                eprintln!("failed to save Nyx session: {error}");
                return (StatusCode::INTERNAL_SERVER_ERROR, "session storage failed")
                    .into_response();
            }
        }
    } else if invalid_cookie {
        Some(session_cookie("", 0, secure_cookie))
    } else {
        None
    };

    if let Some(cookie) = cookie {
        match HeaderValue::from_str(&cookie) {
            Ok(value) => {
                response.headers_mut().append(header::SET_COOKIE, value);
            }
            Err(error) => {
                eprintln!("failed to construct Nyx session cookie: {error}");
                return (StatusCode::INTERNAL_SERVER_ERROR, "session cookie failed")
                    .into_response();
            }
        }
    }
    response
}

fn session_cookie(value: &str, max_age: u64, secure: bool) -> String {
    format!(
        "nyx_session={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{}",
        if secure { "; Secure" } else { "" }
    )
}

fn unix_timestamp() -> Result<i64, SessionError> {
    i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())
        .map_err(|_| SessionError::TtlTooLarge)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        body::{to_bytes, Body},
        extract::Extension,
        http::{header, Request},
        routing::get,
    };
    use tower::ServiceExt;

    async fn increment_session(Extension(session): Extension<SessionContext>) -> String {
        let current = session.get::<u64>("count").unwrap().unwrap_or_default();
        session.set("count", current + 1).unwrap();
        (current + 1).to_string()
    }

    async fn destroy_session(Extension(session): Extension<SessionContext>) -> &'static str {
        session.destroy().unwrap();
        "signed out"
    }

    #[tokio::test]
    async fn sessions_round_trip_and_reject_tampering() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let store = SessionStore::new(
            database,
            b"a signing key with at least 32 bytes",
            Duration::from_secs(60),
        )
        .await
        .unwrap();
        let mut session = Session::new();
        session.set("user_id", 42_i64).unwrap();
        let (_, cookie) = store.save(session).await.unwrap();

        let loaded = store.load(&cookie).await.unwrap().unwrap();
        assert_eq!(loaded.get::<i64>("user_id").unwrap(), Some(42));
        let mut tampered = cookie.clone();
        tampered.replace_range(..1, if &cookie[..1] == "a" { "b" } else { "a" });
        assert!(store.load(&tampered).await.unwrap().is_none());
        assert!(store.delete(&cookie).await.unwrap());
        assert!(store.load(&cookie).await.unwrap().is_none());
    }

    #[tokio::test]
    async fn rejects_short_signing_keys() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let result = SessionStore::new(database, b"short", Duration::from_secs(60)).await;
        assert!(matches!(result, Err(SessionError::SecretTooShort)));
    }

    #[tokio::test]
    async fn session_layer_loads_saves_and_clears_signed_cookie() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let store = SessionStore::new(
            database,
            b"a signing key with at least 32 bytes",
            Duration::from_secs(60),
        )
        .await
        .unwrap();
        let app = layer(
            Router::new()
                .route("/", get(increment_session))
                .route("/logout", get(destroy_session)),
            store,
        );

        let first = app
            .clone()
            .oneshot(Request::builder().uri("/").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(to_bytes(first.into_body(), usize::MAX).await.unwrap(), "1");

        let cookie = app
            .clone()
            .oneshot(Request::builder().uri("/").body(Body::empty()).unwrap())
            .await
            .unwrap();
        let token = cookie
            .headers()
            .get(header::SET_COOKIE)
            .unwrap()
            .to_str()
            .unwrap()
            .split(';')
            .next()
            .unwrap()
            .to_string();
        let cookie_response = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header(header::COOKIE, &token)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(
            to_bytes(cookie_response.into_body(), usize::MAX)
                .await
                .unwrap(),
            "2"
        );

        let logout = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/logout")
                    .header(header::COOKIE, &token)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(logout
            .headers()
            .get(header::SET_COOKIE)
            .unwrap()
            .to_str()
            .unwrap()
            .contains("Max-Age=0"));
        let logged_out = app
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header(header::COOKIE, &token)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(
            to_bytes(logged_out.into_body(), usize::MAX).await.unwrap(),
            "1"
        );
    }
}
