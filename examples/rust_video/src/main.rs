use futures_util::StreamExt;
use nyx::{
    accounts::{Account, Accounts},
    axum::{
        body::Body,
        extract::{
            ws::{Message, WebSocket, WebSocketUpgrade},
            DefaultBodyLimit, Form, Multipart, Path, Query, State,
        },
        http::{
            header::{self, HeaderMap, HeaderValue},
            uri::{Authority, Uri},
            StatusCode,
        },
        response::{Html, IntoResponse, Redirect, Response},
        routing::{get, post},
        Router,
    },
    database::{self, Database, DatabaseKind, Value},
    events::EventBus,
    session::{Session, SessionStore},
    tokio,
    upload::{self, StoredUpload, UploadError},
};
use serde::Deserialize;
use std::{
    env, io,
    path::{Path as FsPath, PathBuf},
    sync::Arc,
    time::Duration,
};

const SESSION_COOKIE: &str = "reelhouse_session";
const MAX_UPLOAD_BYTES: u64 = 2 * 1024 * 1024 * 1024;
const ALLOWED_TYPES: &[(&str, &str)] = &[
    ("mp4", "video/mp4"),
    ("webm", "video/webm"),
    ("ogv", "video/ogg"),
    ("mov", "video/quicktime"),
    ("mkv", "video/x-matroska"),
];

#[derive(Clone)]
struct AppState {
    database: Database,
    accounts: Accounts,
    sessions: SessionStore,
    events: EventBus,
    limiter: nyx::cache::RateLimiter,
    video_dir: Arc<PathBuf>,
    secure_cookie: bool,
}

#[derive(Clone)]
struct Video {
    id: i64,
    username: String,
    title: String,
    extension: String,
    mime_type: String,
    size: i64,
    views: i64,
}

#[derive(Deserialize)]
struct AccountForm {
    username: String,
    password: String,
}

#[derive(Deserialize)]
struct LoginForm {
    username: String,
    password: String,
    next: Option<String>,
}

#[derive(Deserialize)]
struct WatchQuery {
    #[serde(default)]
    next: Option<String>,
}

fn session_secret() -> io::Result<Vec<u8>> {
    match env::var("NYX_SESSION_SECRET") {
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
                    "NYX_SESSION_SECRET must be set to at least 32 bytes",
                ))
            }
        }
    }
}

async fn initialize() -> Result<AppState, Box<dyn std::error::Error>> {
    let database = Database::connect(
        env::var("DATABASE_URL").ok().as_deref(),
        env::var("SQLITE_FILE").unwrap_or_else(|_| "reelhouse.db".to_string()),
        false,
    )
    .await?;
    let accounts = Accounts::new(database.clone()).await?;
    let sessions = SessionStore::new(
        database.clone(),
        session_secret()?,
        Duration::from_secs(60 * 60 * 24 * 14),
    )
    .await?;
    let events = EventBus::new(database.clone()).await?;
    let limiter = nyx::cache::RateLimiter::new(database.clone()).await?;
    let id_type = match database.kind() {
        DatabaseKind::Sqlite => "INTEGER PRIMARY KEY AUTOINCREMENT",
        DatabaseKind::Postgres => "BIGSERIAL PRIMARY KEY",
    };
    database
        .execute(
            &format!(
                "CREATE TABLE IF NOT EXISTS videos (
                    id {id_type},
                    user_id BIGINT NOT NULL,
                    username TEXT NOT NULL,
                    title TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    size BIGINT NOT NULL,
                    views BIGINT NOT NULL DEFAULT 0,
                    created BIGINT NOT NULL
                )"
            ),
            &[],
        )
        .await?;
    let video_dir = PathBuf::from(env::var("VIDEO_DATA").unwrap_or_else(|_| "video-data".into()));
    tokio::fs::create_dir_all(&video_dir).await?;
    let secure_cookie = env::var("NYX_COOKIE_SECURE")
        .map(|value| value.trim().eq_ignore_ascii_case("true"))
        .unwrap_or(false)
        || env::var_os("NYX_TLS_CERT").is_some_and(|value| !value.is_empty());
    Ok(AppState {
        database,
        accounts,
        sessions,
        events,
        limiter,
        video_dir: Arc::new(video_dir),
        secure_cookie,
    })
}

fn app(state: AppState) -> Result<Router, io::Error> {
    let upload_body_limit =
        usize::try_from(MAX_UPLOAD_BYTES + 64 * 1024).map_err(io::Error::other)?;
    Ok(Router::new()
        .route("/", get(index))
        .route("/register", get(register_page).post(register))
        .route("/login", get(login_page).post(login))
        .route("/logout", post(logout))
        .route(
            "/upload",
            get(upload_page)
                .post(upload_video)
                .layer(DefaultBodyLimit::max(upload_body_limit)),
        )
        .route("/watch/{video_id}", get(watch))
        .route("/video/{video_id}", get(play_video))
        .route("/chat/{video_id}", get(chat))
        .with_state(state))
}

async fn current_user(
    state: &AppState,
    headers: &HeaderMap,
) -> Result<Option<Account>, StatusCode> {
    let Some(cookie) = cookie_value(headers, SESSION_COOKIE) else {
        return Ok(None);
    };
    let Some(session) = state.sessions.load(cookie).await.map_err(internal)? else {
        return Ok(None);
    };
    session.get("account").map_err(internal)
}

fn cookie_value<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    headers
        .get(header::COOKIE)?
        .to_str()
        .ok()?
        .split(';')
        .filter_map(|part| part.trim().split_once('='))
        .find_map(|(key, value)| (key == name).then_some(value))
}

fn normalize_username(username: &str) -> String {
    username.trim().to_ascii_lowercase()
}

fn same_origin(headers: &HeaderMap, request_uri: &Uri, secure: bool) -> bool {
    let origins = headers.get_all(header::ORIGIN);
    let mut origin_values = origins.iter();
    let Some(origin_value) = origin_values.next() else {
        return true;
    };
    if origin_values.next().is_some() {
        return false;
    }
    let Ok(origin_text) = origin_value.to_str() else {
        return false;
    };
    let Ok(origin_uri) = origin_text.parse::<Uri>() else {
        return false;
    };
    let expected_scheme = if secure { "https" } else { "http" };
    if !origin_uri
        .scheme_str()
        .is_some_and(|scheme| scheme.eq_ignore_ascii_case(expected_scheme))
        || origin_uri.path() != "/"
        || origin_uri.query().is_some()
    {
        return false;
    }
    let Some(origin_authority) = origin_uri.authority() else {
        return false;
    };
    if origin_authority.as_str().contains('@') {
        return false;
    }
    let request_authority = headers
        .get(header::HOST)
        .and_then(|host| host.to_str().ok())
        .and_then(|host| host.parse::<Authority>().ok())
        .or_else(|| request_uri.authority().cloned());
    let Some(request_authority) = request_authority else {
        return false;
    };
    if request_authority.as_str().contains('@')
        || !origin_authority
            .host()
            .eq_ignore_ascii_case(request_authority.host())
    {
        return false;
    }
    let default_port = if expected_scheme.eq_ignore_ascii_case("https") {
        443
    } else {
        80
    };
    origin_authority.port_u16().unwrap_or(default_port)
        == request_authority.port_u16().unwrap_or(default_port)
}

fn session_cookie(value: &str, secure: bool) -> String {
    format!(
        "{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age=1209600{}",
        if secure { "; Secure" } else { "" }
    )
}

fn cleared_cookie(secure: bool) -> String {
    format!(
        "{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0{}",
        if secure { "; Secure" } else { "" }
    )
}

async fn save_login(state: &AppState, account: Account) -> Result<String, StatusCode> {
    let mut session = Session::new();
    session.set("account", account).map_err(internal)?;
    let (_, cookie) = state.sessions.save(session).await.map_err(internal)?;
    Ok(session_cookie(&cookie, state.secure_cookie))
}

fn page(title: &str, user: Option<&Account>, content: &str) -> Html<String> {
    let account_links = match user {
        Some(account) => format!(
            "{} <form method=\"post\" action=\"/logout\"><button class=\"link\">log out</button></form>",
            nyx::escape_html(&account.username)
        ),
        None => "<a href=\"/login\">log in</a><a href=\"/register\">sign up</a>".to_string(),
    };
    Html(format!(
        r#"<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{}</title><style>
body{{font:15px/1.45 system-ui,sans-serif;margin:0;background:#111;color:#eee}}a{{color:#6cb6ff}}header{{background:#1c1c1c;padding:.6em 1em;display:flex;gap:1em;align-items:center}}header .grow{{flex:1}}.logo{{font-weight:700;color:#f5a623;text-decoration:none;font-size:1.2em}}main{{max-width:60em;margin:1em auto;padding:0 1em}}.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(14em,1fr));gap:1em}}.card{{background:#1c1c1c;border-radius:8px;padding:.8em}}.meta{{color:#999;font-size:.85em}}video{{width:100%;background:#000;border-radius:8px}}#chat{{background:#1c1c1c;border-radius:8px;padding:.6em;height:14em;overflow:auto;margin:.6em 0}}form.box{{display:grid;gap:.5em;max-width:28em}}input,button{{font:inherit;padding:.4em;border-radius:4px;border:1px solid #444;background:#222;color:#eee}}button.link{{border:0;background:none;color:#6cb6ff;padding:0}}.error{{color:#ff6b6b}}
</style></head><body><header><a class="logo" href="/">Reelhouse</a><a href="/upload">upload</a><span class="grow"></span>{account_links}</header><main>{content}</main>{}</body></html>"#,
        nyx::escape_html(title),
        if content.contains("id=\"chat\"") {
            r#"<script>
const box=document.getElementById("chat");
if(box){const scheme=location.protocol==="https:"?"wss://":"ws://";const socket=new WebSocket(scheme+location.host+"/chat/"+box.dataset.video);
socket.onmessage=e=>{const m=JSON.parse(e.data),line=document.createElement("div");line.textContent=(m.user?m.user+": ":"")+m.text;box.appendChild(line);box.scrollTop=box.scrollHeight;};
const form=document.getElementById("chat-form");if(form)form.onsubmit=e=>{e.preventDefault();const input=document.getElementById("chat-text");if(input.value.trim())socket.send(input.value);input.value="";};}
</script>"#
        } else {
            ""
        },
    ))
}

async fn index(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Html<String>, StatusCode> {
    let rows = state
        .database
        .fetch_all(
            "SELECT id, username, title, extension, mime_type, size, views FROM videos ORDER BY id DESC LIMIT 60",
            &[],
        )
        .await
        .map_err(internal)?;
    let videos = rows
        .iter()
        .map(video_from_row)
        .collect::<Result<Vec<_>, _>>()
        .map_err(internal)?;
    let user = current_user(&state, &headers).await?;
    let cards = videos
        .iter()
        .map(|video| {
            format!(
                "<div class=\"card\"><a href=\"/watch/{}\"><b>{}</b></a><div class=\"meta\">{}, {} views</div></div>",
                video.id,
                nyx::escape_html(&video.title),
                nyx::escape_html(&video.username),
                video.views
            )
        })
        .collect::<String>();
    let content = if videos.is_empty() {
        "<h1>Videos</h1><p>No videos yet. <a href=\"/upload\">Upload the first one.</a></p>".into()
    } else {
        format!("<h1>Videos</h1><div class=\"grid\">{cards}</div>")
    };
    Ok(page("Reelhouse", user.as_ref(), &content))
}

async fn register_page(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Html<String>, StatusCode> {
    let user = current_user(&state, &headers).await?;
    Ok(account_form(
        "Sign up",
        None,
        user.as_ref(),
        "/register",
        false,
    ))
}

async fn register(
    State(state): State<AppState>,
    Form(form): Form<AccountForm>,
) -> Result<Response, StatusCode> {
    let account = state
        .accounts
        .register(&form.username, &form.password)
        .await
        .map_err(|error| {
            let content = format!(
                "<h1>Sign up</h1><p class=\"error\">{}</p>{}",
                nyx::escape_html(&error.to_string()),
                account_fields("/register", false, None)
            );
            (StatusCode::BAD_REQUEST, page("Sign up", None, &content)).into_response()
        });
    match account {
        Ok(account) => {
            let cookie = save_login(&state, account).await?;
            let mut response = Redirect::to("/").into_response();
            response.headers_mut().insert(
                header::SET_COOKIE,
                HeaderValue::from_str(&cookie).map_err(internal)?,
            );
            Ok(response)
        }
        Err(response) => Ok(response),
    }
}

async fn login_page(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<WatchQuery>,
) -> Result<Html<String>, StatusCode> {
    let user = current_user(&state, &headers).await?;
    Ok(account_form(
        "Log in",
        query.next.as_deref(),
        user.as_ref(),
        "/login",
        true,
    ))
}

async fn login(
    State(state): State<AppState>,
    Form(form): Form<LoginForm>,
) -> Result<Response, StatusCode> {
    let username = normalize_username(&form.username);
    if username.chars().count() > 32 || username.len() > 128 {
        return Err(StatusCode::BAD_REQUEST);
    }
    if !state
        .limiter
        .check(&format!("login:{username}"), 10, Duration::from_secs(300))
        .await
        .map_err(internal)?
        .allowed
    {
        return Err(StatusCode::TOO_MANY_REQUESTS);
    }
    let account = state
        .accounts
        .authenticate(&username, &form.password)
        .await
        .map_err(internal)?;
    let Some(account) = account else {
        let content = format!(
            "<h1>Log in</h1><p class=\"error\">Wrong username or password</p>{}",
            account_fields("/login", true, None)
        );
        return Ok((StatusCode::UNAUTHORIZED, page("Log in", None, &content)).into_response());
    };
    let mut response =
        Redirect::to(&safe_next(form.next.as_deref().unwrap_or("/"))).into_response();
    response.headers_mut().insert(
        header::SET_COOKIE,
        HeaderValue::from_str(&save_login(&state, account).await?).map_err(internal)?,
    );
    Ok(response)
}

async fn logout(State(state): State<AppState>, headers: HeaderMap) -> Result<Response, StatusCode> {
    if let Some(cookie) = cookie_value(&headers, SESSION_COOKIE) {
        state.sessions.delete(cookie).await.map_err(internal)?;
    }
    let mut response = Redirect::to("/").into_response();
    response.headers_mut().insert(
        header::SET_COOKIE,
        HeaderValue::from_str(&cleared_cookie(state.secure_cookie)).map_err(internal)?,
    );
    Ok(response)
}

async fn upload_page(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Html<String>, StatusCode> {
    let Some(user) = current_user(&state, &headers).await? else {
        return Err(StatusCode::UNAUTHORIZED);
    };
    Ok(page(
        "Upload",
        Some(&user),
        "<h1>Upload a video</h1><form class=\"box\" method=\"post\" enctype=\"multipart/form-data\"><input name=\"title\" placeholder=\"Title\" maxlength=\"200\" required><input name=\"video\" type=\"file\" accept=\"video/*\" required><button>Upload</button></form><p class=\"meta\">Uploads are streamed to disk, not held in memory.</p>",
    ))
}

async fn upload_video(
    State(state): State<AppState>,
    headers: HeaderMap,
    mut multipart: Multipart,
) -> Result<Response, StatusCode> {
    let Some(user) = current_user(&state, &headers).await? else {
        return Err(StatusCode::UNAUTHORIZED);
    };
    if !state
        .limiter
        .check(
            &format!("upload:{}", user.id),
            20,
            Duration::from_secs(3600),
        )
        .await
        .map_err(internal)?
        .allowed
    {
        return Err(StatusCode::TOO_MANY_REQUESTS);
    }
    let mut title = None;
    let mut stored: Option<(StoredUpload, String, String)> = None;
    loop {
        let field = match multipart.next_field().await {
            Ok(Some(field)) => field,
            Ok(None) => break,
            Err(error) => {
                internal(error);
                if let Some((upload, _, _)) = &stored {
                    cleanup_temp_file(&upload.path).await?;
                }
                return Err(StatusCode::BAD_REQUEST);
            }
        };
        match field.name() {
            Some("title") => {
                let value = match field.text().await {
                    Ok(value) => value,
                    Err(error) => {
                        internal(error);
                        if let Some((upload, _, _)) = &stored {
                            cleanup_temp_file(&upload.path).await?;
                        }
                        return Err(StatusCode::BAD_REQUEST);
                    }
                };
                title = Some(value.trim().chars().take(200).collect::<String>());
            }
            Some("video") if stored.is_none() => {
                let filename = field.file_name().unwrap_or("").to_ascii_lowercase();
                let extension = FsPath::new(&filename)
                    .extension()
                    .and_then(|value| value.to_str())
                    .unwrap_or("");
                let Some(mime) = allowed_mime(extension) else {
                    return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE);
                };
                let declared = field.content_type().map(str::to_ascii_lowercase);
                if declared.as_deref().is_some_and(|value| value != mime) {
                    return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE);
                }
                let result = upload::store_field(field, state.video_dir.as_ref(), MAX_UPLOAD_BYTES)
                    .await
                    .map_err(upload_status)?;
                stored = Some((result, extension.to_string(), mime.to_string()));
            }
            _ => {}
        }
    }
    let title = match title.filter(|value| !value.is_empty()) {
        Some(title) => title,
        None => {
            if let Some((upload, _, _)) = &stored {
                cleanup_temp_file(&upload.path).await?;
            }
            return Err(StatusCode::BAD_REQUEST);
        }
    };
    let (upload, extension, mime) = stored.ok_or(StatusCode::BAD_REQUEST)?;
    let size = match i64::try_from(upload.size) {
        Ok(size) => size,
        Err(error) => {
            cleanup_temp_file(&upload.path).await?;
            return Err(internal(error));
        }
    };
    let created = match unix_now() {
        Ok(created) => created,
        Err(status) => {
            cleanup_temp_file(&upload.path).await?;
            return Err(status);
        }
    };
    let inserted = state
        .database
        .fetch_optional(
            "INSERT INTO videos (user_id, username, title, extension, mime_type, size, created)
             VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
            &[
                Value::Integer(user.id),
                Value::Text(user.username),
                Value::Text(title),
                Value::Text(extension.clone()),
                Value::Text(mime),
                Value::Integer(size),
                Value::Integer(created),
            ],
        )
        .await;
    let row = match inserted {
        Ok(Some(row)) => row,
        Ok(None) => {
            cleanup_temp_file(&upload.path).await?;
            return Err(StatusCode::INTERNAL_SERVER_ERROR);
        }
        Err(error) => {
            let status = internal(error);
            cleanup_temp_file(&upload.path).await?;
            return Err(status);
        }
    };
    let video_id = match database::integer(&row, "id") {
        Ok(video_id) => video_id,
        Err(error) => {
            let status = internal(error);
            cleanup_temp_file(&upload.path).await?;
            return Err(status);
        }
    };
    let final_path = state.video_dir.join(format!("{video_id}.{extension}"));
    if let Err(error) = tokio::fs::rename(&upload.path, &final_path).await {
        let status = internal(error);
        let file_cleanup = cleanup_temp_file(&upload.path).await;
        if let Err(error) = state
            .database
            .execute(
                "DELETE FROM videos WHERE id = ?",
                &[Value::Integer(video_id)],
            )
            .await
        {
            internal(error);
        }
        file_cleanup?;
        return Err(status);
    }
    Ok(Redirect::to(&format!("/watch/{video_id}")).into_response())
}

async fn watch(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Result<Html<String>, StatusCode> {
    let video = fetch_video(&state, &id).await?;
    let user = current_user(&state, &headers).await?;
    let chat_form = if user.is_some() {
        "<form id=\"chat-form\" class=\"box\" style=\"grid-template-columns:1fr auto\"><input id=\"chat-text\" autocomplete=\"off\" maxlength=\"300\" placeholder=\"Say something\"><button>Send</button></form>"
    } else {
        "<p><a href=\"/login\">Log in</a> to chat.</p>"
    };
    let content = format!(
        "<h1>{}</h1><video controls preload=\"metadata\" src=\"/video/{}\"></video><p class=\"meta\">by {}, {} views, {}</p><h3>Live chat</h3><div id=\"chat\" data-video=\"{}\"></div>{}",
        nyx::escape_html(&video.title),
        video.id,
        nyx::escape_html(&video.username),
        video.views,
        readable_size(u64::try_from(video.size).map_err(internal)?),
        video.id,
        chat_form
    );
    Ok(page(&video.title, user.as_ref(), &content))
}

async fn play_video(
    State(state): State<AppState>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> Result<Response, StatusCode> {
    let video = fetch_video(&state, &id).await?;
    let path = state
        .video_dir
        .join(format!("{}.{}", video.id, video.extension));
    let metadata = tokio::fs::metadata(&path)
        .await
        .map_err(|_| StatusCode::NOT_FOUND)?;
    let size = metadata.len();
    let range = match headers.get(header::RANGE).and_then(|v| v.to_str().ok()) {
        Some(value) => match parse_range(value, size) {
            Some(range) => Some(range),
            None => {
                let mut response = StatusCode::RANGE_NOT_SATISFIABLE.into_response();
                response.headers_mut().insert(
                    header::CONTENT_RANGE,
                    HeaderValue::from_str(&format!("bytes */{size}")).map_err(internal)?,
                );
                return Ok(response);
            }
        },
        None => None,
    };
    let (start, end, status) = match range {
        Some((start, end)) => (start, end, StatusCode::PARTIAL_CONTENT),
        None => (0, size.saturating_sub(1), StatusCode::OK),
    };
    if range.is_none_or(|(start, _)| start == 0) {
        state
            .database
            .execute(
                "UPDATE videos SET views = views + 1 WHERE id = ?",
                &[Value::Integer(video.id)],
            )
            .await
            .map_err(internal)?;
    }
    let length = if size == 0 { 0 } else { end - start + 1 };
    let body = if length == 0 {
        Body::empty()
    } else {
        Body::from_stream(file_stream(path, start, length))
    };
    let mut response = Response::new(body);
    *response.status_mut() = status;
    let response_headers = response.headers_mut();
    response_headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_str(&video.mime_type).map_err(internal)?,
    );
    response_headers.insert(header::ACCEPT_RANGES, HeaderValue::from_static("bytes"));
    response_headers.insert(
        header::CONTENT_LENGTH,
        HeaderValue::from_str(&length.to_string()).map_err(internal)?,
    );
    if status == StatusCode::PARTIAL_CONTENT {
        response_headers.insert(
            header::CONTENT_RANGE,
            HeaderValue::from_str(&format!("bytes {start}-{end}/{size}")).map_err(internal)?,
        );
    }
    Ok(response)
}

async fn chat(
    State(state): State<AppState>,
    Path(id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    ws: WebSocketUpgrade,
) -> Result<Response, StatusCode> {
    if !same_origin(&headers, &uri, state.secure_cookie) {
        return Err(StatusCode::FORBIDDEN);
    }
    let video = fetch_video(&state, &id).await?;
    let user = current_user(&state, &headers).await?;
    Ok(ws.on_upgrade(move |socket| chat_socket(state, socket, video.id, user)))
}

async fn chat_socket(state: AppState, mut socket: WebSocket, video_id: i64, user: Option<Account>) {
    let channel = format!("reelhouse:video:{video_id}");
    let after_id = match state
        .database
        .fetch_optional(
            "SELECT id FROM nyx_events WHERE channel = ? ORDER BY id DESC LIMIT 1",
            &[Value::Text(channel.clone())],
        )
        .await
    {
        Ok(Some(row)) => match database::integer(&row, "id") {
            Ok(id) => id,
            Err(error) => {
                close_chat(&mut socket, &format!("chat history lookup failed: {error}")).await;
                return;
            }
        },
        Ok(None) => 0,
        Err(error) => {
            close_chat(&mut socket, &format!("chat history lookup failed: {error}")).await;
            return;
        }
    };
    let mut events = Box::pin(state.events.subscribe(channel, after_id));
    let welcome = if user.is_some() {
        "welcome, you can chat"
    } else {
        "welcome, you can read along"
    };
    if socket
        .send(Message::Text(
            serde_json::json!({"user": "", "text": welcome})
                .to_string()
                .into(),
        ))
        .await
        .is_err()
    {
        eprintln!("chat websocket closed before welcome could be sent");
        return;
    }
    loop {
        tokio::select! {
            incoming = socket.recv() => {
                match incoming {
                    Some(Ok(Message::Text(text))) => {
                        let Some(account) = user.as_ref() else { continue };
                        let message = text.trim();
                        if message.is_empty() || message.chars().count() > 300 || message.len() > 1200 {
                            continue;
                        }
                        let allowed = match state.limiter.check(
                            &format!("chat:{}", account.id),
                            20,
                            Duration::from_secs(60),
                        ).await {
                            Ok(result) => result.allowed,
                            Err(error) => {
                                close_chat(&mut socket, &format!("chat rate limiter failed: {error}")).await;
                                break;
                            }
                        };
                        if !allowed {
                            continue;
                        }
                        let event = serde_json::json!({
                            "user": account.username,
                            "text": message,
                        });
                        if let Err(error) = state.events.publish(&format!("reelhouse:video:{video_id}"), &event).await {
                            close_chat(&mut socket, &format!("chat event write failed: {error}")).await;
                            break;
                        }
                    }
                    Some(Ok(Message::Close(_))) | None | Some(Err(_)) => break,
                    _ => {}
                }
            }
            event = events.next() => {
                match event {
                    Some(Ok(event)) => {
                        if socket.send(Message::Text(event.data.to_string().into())).await.is_err() {
                            break;
                        }
                    }
                    Some(Err(error)) => {
                        close_chat(&mut socket, &format!("chat event read failed: {error}")).await;
                        break;
                    }
                    None => break,
                }
            }
        }
    }
}

async fn close_chat(socket: &mut WebSocket, reason: &str) {
    eprintln!("{reason}");
    let frame = nyx::axum::extract::ws::CloseFrame {
        code: 1011,
        reason: "server error".into(),
    };
    if let Err(error) = socket.send(Message::Close(Some(frame))).await {
        eprintln!("failed to close chat websocket after error: {error}");
    }
}

async fn fetch_video(state: &AppState, id: &str) -> Result<Video, StatusCode> {
    let id = id.parse::<i64>().map_err(|_| StatusCode::NOT_FOUND)?;
    let row = state
        .database
        .fetch_optional(
            "SELECT id, username, title, extension, mime_type, size, views FROM videos WHERE id = ?",
            &[Value::Integer(id)],
        )
        .await
        .map_err(internal)?
        .ok_or(StatusCode::NOT_FOUND)?;
    video_from_row(&row).map_err(internal)
}

fn video_from_row(row: &sqlx::any::AnyRow) -> Result<Video, sqlx::Error> {
    Ok(Video {
        id: database::integer(row, "id")?,
        username: database::text(row, "username")?,
        title: database::text(row, "title")?,
        extension: database::text(row, "extension")?,
        mime_type: database::text(row, "mime_type")?,
        size: database::integer(row, "size")?,
        views: database::integer(row, "views")?,
    })
}

fn account_form(
    title: &str,
    next: Option<&str>,
    user: Option<&Account>,
    action: &str,
    is_login: bool,
) -> Html<String> {
    let next = safe_next(next.unwrap_or("/"));
    let content = format!(
        "<h1>{}</h1>{}",
        title,
        account_fields(action, is_login, if is_login { Some(&next) } else { None },)
    );
    page(title, user, &content)
}

fn account_fields(action: &str, is_login: bool, next: Option<&str>) -> String {
    format!(
        "<form class=\"box\" method=\"post\" action=\"{}\">{}<input name=\"username\" placeholder=\"username\" required {} maxlength=\"32\"><input name=\"password\" type=\"password\" placeholder=\"password (8+ characters)\" required {}><button>{}</button></form>",
        nyx::escape_html(action),
        if is_login {
            format!("<input type=\"hidden\" name=\"next\" value=\"{}\">", nyx::escape_html(next.unwrap_or("/")))
        } else {
            String::new()
        },
        if is_login { "" } else { "minlength=\"3\"" },
        if is_login { "" } else { "minlength=\"8\"" },
        if is_login { "Log in" } else { "Create account" }
    )
}

fn safe_next(value: &str) -> String {
    if value.starts_with('/')
        && !value.starts_with("//")
        && !value.contains('\\')
        && !value.chars().any(char::is_control)
    {
        value.to_string()
    } else {
        "/".to_string()
    }
}

fn parse_range(value: &str, size: u64) -> Option<(u64, u64)> {
    if size == 0 {
        return None;
    }
    let range = value.strip_prefix("bytes=")?;
    if range.contains(',') {
        return None;
    }
    let (start, end) = range.split_once('-')?;
    if start.is_empty() {
        let suffix = end.parse::<u64>().ok()?;
        if suffix == 0 {
            return None;
        }
        return Some((size.saturating_sub(suffix), size - 1));
    }
    let start = start.parse::<u64>().ok()?;
    if start >= size {
        return None;
    }
    let end = if end.is_empty() {
        size - 1
    } else {
        end.parse::<u64>().ok()?.min(size - 1)
    };
    (end >= start).then_some((start, end))
}

fn allowed_mime(extension: &str) -> Option<&'static str> {
    ALLOWED_TYPES
        .iter()
        .find_map(|(allowed_extension, mime)| (*allowed_extension == extension).then_some(*mime))
}

fn file_stream(
    path: PathBuf,
    start: u64,
    length: u64,
) -> impl futures_util::Stream<Item = Result<bytes::Bytes, io::Error>> + Send + 'static {
    async_stream::try_stream! {
        use tokio::io::{AsyncReadExt, AsyncSeekExt};
        let mut file = tokio::fs::File::open(path).await?;
        file.seek(io::SeekFrom::Start(start)).await?;
        let mut remaining = length;
        let mut buffer = vec![0u8; 64 * 1024];
        while remaining > 0 {
            let amount = buffer.len().min(usize::try_from(remaining).unwrap_or(usize::MAX));
            let read = file.read(&mut buffer[..amount]).await?;
            if read == 0 {
                break;
            }
            remaining -= u64::try_from(read).map_err(|error| {
                io::Error::new(io::ErrorKind::InvalidData, error.to_string())
            })?;
            yield bytes::Bytes::copy_from_slice(&buffer[..read]);
        }
    }
}

fn upload_status(error: UploadError) -> StatusCode {
    match error {
        UploadError::TooLarge { .. } => StatusCode::PAYLOAD_TOO_LARGE,
        UploadError::InvalidFilename
        | UploadError::EmptyFile
        | UploadError::InvalidLimit
        | UploadError::Multipart(_) => StatusCode::BAD_REQUEST,
        error @ (UploadError::Cleanup(_) | UploadError::Io(_)) => internal(error),
    }
}

async fn cleanup_temp_file(path: &FsPath) -> Result<(), StatusCode> {
    match tokio::fs::remove_file(path).await {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(internal(error)),
    }
}

fn readable_size(mut size: u64) -> String {
    for unit in ["B", "KB", "MB", "GB"] {
        if size < 1024 || unit == "GB" {
            return if unit == "B" {
                format!("{size} B")
            } else {
                format!("{:.1} {unit}", size as f64)
            };
        }
        size /= 1024;
    }
    unreachable!()
}

fn unix_now() -> Result<i64, StatusCode> {
    let seconds = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(internal)?
        .as_secs();
    i64::try_from(seconds).map_err(internal)
}

fn internal(error: impl std::fmt::Display) -> StatusCode {
    eprintln!("request failed: {error}");
    StatusCode::INTERNAL_SERVER_ERROR
}

#[tokio::main]
async fn main() -> io::Result<()> {
    let state = initialize()
        .await
        .map_err(|error| io::Error::other(error.to_string()))?;
    let metrics_database = state.database.clone();
    let host = env::var("NYX_HOST").unwrap_or_else(|_| "127.0.0.1".to_string());
    let port = env::var("NYX_PORT")
        .unwrap_or_else(|_| "8000".to_string())
        .parse::<u16>()
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidInput, error))?;
    nyx::App::from_router(app(state)?)
        .with_compression()
        .with_metrics_and_database(metrics_database)
        .serve((host.as_str(), port))
        .await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_full_open_ended_and_suffix_ranges() {
        assert_eq!(parse_range("bytes=0-4", 10), Some((0, 4)));
        assert_eq!(parse_range("bytes=5-", 10), Some((5, 9)));
        assert_eq!(parse_range("bytes=-3", 10), Some((7, 9)));
        assert_eq!(parse_range("bytes=5-99", 10), Some((5, 9)));
    }

    #[test]
    fn rejects_invalid_and_multiple_ranges() {
        assert_eq!(parse_range("bytes=10-", 10), None);
        assert_eq!(parse_range("bytes=4-2", 10), None);
        assert_eq!(parse_range("bytes=0-1,4-5", 10), None);
        assert_eq!(parse_range("bytes=-0", 10), None);
        assert_eq!(parse_range("bytes=0-", 0), None);
    }

    #[test]
    fn redirects_only_to_local_absolute_paths() {
        assert_eq!(safe_next("/watch/2"), "/watch/2");
        assert_eq!(safe_next("//attacker.invalid"), "/");
        assert_eq!(safe_next("/\\attacker.invalid"), "/");
        assert_eq!(safe_next("/\r\nLocation: https://attacker.invalid"), "/");
        assert_eq!(safe_next("https://attacker.invalid"), "/");
    }

    #[test]
    fn allows_only_configured_video_extensions() {
        assert_eq!(allowed_mime("mp4"), Some("video/mp4"));
        assert_eq!(allowed_mime("webm"), Some("video/webm"));
        assert_eq!(allowed_mime("exe"), None);
        assert_eq!(allowed_mime("MP4"), None);
    }

    #[test]
    fn secure_cookie_attribute_is_applied_to_set_and_clear_cookies() {
        assert!(session_cookie("signed-token", true).ends_with("; Secure"));
        assert!(!session_cookie("signed-token", false).contains("; Secure"));
        assert!(cleared_cookie(true).ends_with("; Secure"));
        assert!(!cleared_cookie(false).contains("; Secure"));
    }

    #[test]
    fn websocket_origin_must_match_scheme_host_and_port() {
        let mut headers = HeaderMap::new();
        headers.insert(header::HOST, HeaderValue::from_static("example.test"));
        let request_uri: Uri = "/chat/9".parse().unwrap();

        assert!(same_origin(&headers, &request_uri, false));
        headers.insert(
            header::ORIGIN,
            HeaderValue::from_static("http://example.test"),
        );
        assert!(same_origin(&headers, &request_uri, false));
        assert!(!same_origin(&headers, &request_uri, true));

        headers.insert(
            header::ORIGIN,
            HeaderValue::from_static("http://other.test"),
        );
        assert!(!same_origin(&headers, &request_uri, false));
        headers.insert(
            header::ORIGIN,
            HeaderValue::from_static("http://example.test:8080"),
        );
        assert!(!same_origin(&headers, &request_uri, false));
    }

    #[test]
    fn login_usernames_are_normalized_before_keying() {
        assert_eq!(normalize_username("  ADA-1  "), "ada-1");
    }
}
