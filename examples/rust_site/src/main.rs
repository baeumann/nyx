use nyx::{
    axum::{
        extract::{Form, Path, Query, State},
        response::{Html, IntoResponse, Redirect},
        routing::get,
        Extension, Json,
    },
    database::{Database, DatabaseKind, Value},
    session::{SessionContext, SessionStore},
    App, Router,
};
use serde_json::json;
use std::{collections::HashMap, error::Error, io, time::Duration};

const CSS: &str = include_str!("../site.css");

#[derive(serde::Deserialize)]
struct GuestbookForm {
    name: String,
    message: String,
}

#[derive(serde::Deserialize, Default)]
struct HomeQuery {
    name: Option<String>,
}

async fn home(Query(query): Query<HomeQuery>) -> Html<String> {
    let name = query.name.as_deref().unwrap_or("world");
    render(
        "Home",
        &format!(
            "<h1>Hello {}!</h1><p>Try <a href=\"/?name=%3Cb%3EBob%3C%2Fb%3E\">a name with HTML in it</a>; it is escaped.</p><h2>A loop</h2><ul><li>1. APPLE</li><li>2. BANANA</li><li>3. &lt;CHERRY&gt;</li></ul><h2>If / else</h2><p>More than two fruits.</p><p>GET /</p>",
            nyx::escape_html(name)
        ),
    )
}

async fn counter(
    Extension(session): Extension<SessionContext>,
) -> Result<Html<String>, nyx::axum::http::StatusCode> {
    let visits = session
        .get::<u64>("visits")
        .map_err(session_error)?
        .unwrap_or(0)
        .checked_add(1)
        .ok_or(nyx::axum::http::StatusCode::INTERNAL_SERVER_ERROR)?;
    session.set("visits", visits).map_err(session_error)?;
    Ok(render(
        "Counter",
        &format!(
            "<h1>Counter</h1><p>You have loaded this page <strong>{visits}</strong> time(s) in this browser.</p>"
        ),
    ))
}

async fn guestbook(
    State(database): State<Database>,
) -> Result<Html<String>, (nyx::axum::http::StatusCode, &'static str)> {
    let rows = database
        .fetch_all(
            "SELECT name, message, created FROM guestbook ORDER BY id DESC LIMIT 50",
            &[],
        )
        .await
        .map_err(database_error)?;
    let mut entries = String::new();
    for row in rows {
        let name = nyx::database::text(&row, "name").map_err(database_error)?;
        let message = nyx::database::text(&row, "message").map_err(database_error)?;
        let created = nyx::database::text(&row, "created").map_err(database_error)?;
        entries.push_str(&format!(
            "<div class=\"entry\"><strong>{}</strong> <small>{}</small><div>{}</div></div>",
            nyx::escape_html(&name),
            nyx::escape_html(&created),
            nyx::escape_html(&message)
        ));
    }
    Ok(render(
        "Guestbook",
        &format!(
            "<h1>Guestbook</h1><form method=\"post\"><label>Name <input name=\"name\" maxlength=\"60\" required></label><label>Message <textarea name=\"message\" rows=\"3\" maxlength=\"500\" required></textarea></label><button>Sign</button></form>{entries}"
        ),
    ))
}

async fn sign_guestbook(
    State(database): State<Database>,
    Form(form): Form<GuestbookForm>,
) -> Result<Redirect, (nyx::axum::http::StatusCode, &'static str)> {
    let name = form.name.trim().chars().take(60).collect::<String>();
    let message = form.message.trim().chars().take(500).collect::<String>();
    if name.is_empty() || message.is_empty() {
        return Err((
            nyx::axum::http::StatusCode::BAD_REQUEST,
            "Please fill in both fields.",
        ));
    }
    database
        .execute(
            "INSERT INTO guestbook (name, message, created)
             VALUES (?, ?, CAST(CURRENT_TIMESTAMP AS TEXT))",
            &[Value::Text(name), Value::Text(message)],
        )
        .await
        .map_err(database_error)?;
    Ok(Redirect::to("/guestbook"))
}

async fn users() -> Html<String> {
    render(
        "Users",
        "<h1>Users</h1><p>Open <a href=\"/users/42\">/users/42</a>.</p>",
    )
}

async fn user(Path(id): Path<String>) -> Result<Html<String>, nyx::axum::http::StatusCode> {
    if !id.bytes().all(|byte| byte.is_ascii_digit()) || id.is_empty() {
        return Err(nyx::axum::http::StatusCode::NOT_FOUND);
    }
    Ok(render(
        &format!("User {id}"),
        &format!("<h1>User {id}</h1><p>This page answers <code>/users/{id}</code>.</p>"),
    ))
}

async fn time(
    Query(query): Query<HashMap<String, String>>,
) -> Result<Json<serde_json::Value>, nyx::axum::http::StatusCode> {
    let time = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(|error| {
            eprintln!("system clock is before the Unix epoch: {error}");
            nyx::axum::http::StatusCode::INTERNAL_SERVER_ERROR
        })?
        .as_secs_f64();
    Ok(Json(json!({
        "time": time,
        "method": "GET",
        "query": query,
    })))
}

async fn stylesheet() -> impl IntoResponse {
    (
        [(
            nyx::axum::http::header::CONTENT_TYPE,
            "text/css; charset=utf-8",
        )],
        CSS,
    )
}

fn render(title: &str, content: &str) -> Html<String> {
    Html(format!(
        r#"<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{}</title><link rel="stylesheet" href="/css/site.css"></head><body><nav><a href="/">Home</a><a href="/guestbook">Guestbook</a><a href="/counter">Counter</a><a href="/users/42">Route params</a><a href="/api/time">JSON</a></nav><main>{}</main></body></html>"#,
        nyx::escape_html(title),
        content
    ))
}

fn database_error(error: impl std::fmt::Display) -> (nyx::axum::http::StatusCode, &'static str) {
    eprintln!("guestbook database request failed: {error}");
    (
        nyx::axum::http::StatusCode::INTERNAL_SERVER_ERROR,
        "Database request failed.",
    )
}

fn session_error(error: impl std::fmt::Display) -> nyx::axum::http::StatusCode {
    eprintln!("counter session request failed: {error}");
    nyx::axum::http::StatusCode::INTERNAL_SERVER_ERROR
}

fn session_secret() -> io::Result<Vec<u8>> {
    match std::env::var("NYX_SESSION_SECRET") {
        Ok(secret) if secret.len() >= 32 => Ok(secret.into_bytes()),
        Ok(_) => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "NYX_SESSION_SECRET must be at least 32 bytes",
        )),
        Err(_) => {
            #[cfg(debug_assertions)]
            {
                eprintln!(
                    "NYX_SESSION_SECRET is unset; using a temporary random key for this debug run."
                );
                Ok(nyx::session::generate_development_secret()?.to_vec())
            }
            #[cfg(not(debug_assertions))]
            {
                Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "set NYX_SESSION_SECRET to a secret of at least 32 bytes",
                ))
            }
        }
    }
}

fn main() -> Result<(), Box<dyn Error>> {
    let runtime = nyx::tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()?;
    runtime.block_on(async {
        let database_url = std::env::var("DATABASE_URL").ok();
        let database = Database::connect(database_url.as_deref(), "site.db", false).await?;
        let id_type = match database.kind() {
            DatabaseKind::Sqlite => "INTEGER PRIMARY KEY AUTOINCREMENT",
            DatabaseKind::Postgres => "BIGSERIAL PRIMARY KEY",
        };
        database
            .execute(
                &format!(
                    "CREATE TABLE IF NOT EXISTS guestbook (
                        id {id_type},
                        name TEXT NOT NULL,
                        message TEXT NOT NULL,
                        created TEXT NOT NULL
                    )"
                ),
                &[],
            )
            .await?;
        let metrics_database = database.clone();
        let secret = session_secret()?;
        let sessions = SessionStore::new(
            database.clone(),
            secret,
            Duration::from_secs(60 * 60 * 24 * 30),
        )
        .await?;
        let router = Router::new()
            .route("/", get(home))
            .route("/counter", get(counter))
            .route("/guestbook", get(guestbook).post(sign_guestbook))
            .route("/users", get(users))
            .route("/users/{id}", get(user))
            .route("/api/time", get(time))
            .route("/css/site.css", get(stylesheet))
            .with_state(database);
        App::from_router(router)
            .with_session_store(sessions)
            .with_compression()
            .with_metrics_and_database(metrics_database)
            .run_async()
            .await?;
        Ok::<(), Box<dyn Error>>(())
    })?;
    Ok(())
}
