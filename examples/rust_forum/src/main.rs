use nyx::{
    accounts::{AccountError, Accounts},
    axum::{
        extract::{Form, Path, Query, State},
        http::{header, HeaderMap, StatusCode},
        response::{Html, IntoResponse, Redirect},
    },
    cache::{CacheStore, RateLimiter},
    database::{integer, text, Database, DatabaseKind, Value},
    events::EventBus,
    routing::{get, post},
    session::{Session, SessionStore},
    App,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::HashMap,
    fmt, io,
    sync::Arc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

#[derive(Debug)]
struct AppError {
    context: &'static str,
}

impl AppError {
    fn new(context: &'static str, detail: impl fmt::Display) -> Self {
        let detail = detail.to_string();
        eprintln!("forum 500: {context}: {detail}");
        Self { context }
    }
}

impl From<sqlx::Error> for AppError {
    fn from(error: sqlx::Error) -> Self {
        Self::new("database operation failed", error)
    }
}

impl From<nyx::session::SessionError> for AppError {
    fn from(error: nyx::session::SessionError) -> Self {
        Self::new("session operation failed", error)
    }
}

impl From<nyx::cache::StoreError> for AppError {
    fn from(error: nyx::cache::StoreError) -> Self {
        Self::new("cache/rate-limit operation failed", error)
    }
}

impl From<nyx::events::EventBusError> for AppError {
    fn from(error: nyx::events::EventBusError) -> Self {
        Self::new("event operation failed", error)
    }
}

impl From<AccountError> for AppError {
    fn from(error: AccountError) -> Self {
        Self::new("account operation failed", error)
    }
}

impl IntoResponse for AppError {
    fn into_response(self) -> nyx::axum::response::Response {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            format!("Internal server error ({})", nyx::escape_html(self.context)),
        )
            .into_response()
    }
}

#[derive(Clone)]
struct StateData {
    database: Database,
    accounts: Accounts,
    sessions: SessionStore,
    cache: CacheStore,
    limiter: RateLimiter,
    events: EventBus,
    cookie_secure: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct PostSummary {
    id: i64,
    board: String,
    username: String,
    title: String,
    body: String,
    score: i64,
    comments: i64,
    created: i64,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct Comment {
    id: i64,
    post_id: i64,
    parent_id: Option<i64>,
    username: String,
    body: String,
    score: i64,
    created: i64,
}

struct CommentRenderContext<'a> {
    account: Option<&'a nyx::accounts::Account>,
    replies: &'a HashMap<Option<i64>, Vec<Comment>>,
    board: &'a str,
    post_id: i64,
    votes: &'a HashMap<i64, i64>,
    current: i64,
}

fn render_comments(
    context: &CommentRenderContext<'_>,
    parent: Option<i64>,
    depth: usize,
) -> String {
    let mut out = String::new();
    for comment in context.replies.get(&parent).into_iter().flatten() {
        if depth >= 8 {
            continue;
        }
        let mut reply = String::new();
        if context.account.is_some() {
            reply.push_str(&format!(
                r#"<details><summary class="meta">reply</summary><form method="post"><input type="hidden" name="parent" value="{}"><textarea name="body" rows="2" required></textarea><button>Reply</button></form></details>"#,
                comment.id
            ));
        }
        out.push_str(&format!(
            r#"<div class="comment" style="margin-left:{}em"><div style="display:flex;gap:.6em">{}<div><div class="meta"><a href="/u/{}">{}</a>, {}</div><div class="text">{}</div>{}</div></div></div>"#,
            depth as f64 * 1.2,
            vote_buttons(
                "comment",
                comment.id,
                comment.score,
                *context.votes.get(&comment.id).unwrap_or(&0),
                &format!("/b/{}/{}", context.board, context.post_id),
            ),
            nyx::escape_html(&comment.username),
            nyx::escape_html(&comment.username),
            time_ago(context.current, comment.created),
            nyx::escape_html(&comment.body),
            reply
        ));
        out.push_str(&render_comments(context, Some(comment.id), depth + 1));
    }
    out
}

fn now() -> Result<i64, AppError> {
    let seconds = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|error| AppError::new("system clock failure", error))?
        .as_secs();
    i64::try_from(seconds).map_err(|error| AppError::new("timestamp outside i64 range", error))
}

fn time_ago(current: i64, created: i64) -> String {
    let seconds = current.saturating_sub(created).max(0);
    if seconds >= 86400 {
        format!("{}d ago", seconds / 86400)
    } else if seconds >= 3600 {
        format!("{}h ago", seconds / 3600)
    } else if seconds >= 60 {
        format!("{}m ago", seconds / 60)
    } else {
        "just now".to_string()
    }
}

fn valid_board(board: &str) -> bool {
    (2..=40).contains(&board.len())
        && board
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
}

fn local_address(url: Option<&str>) -> &str {
    match url {
        Some(v)
            if v.starts_with('/')
                && !v.starts_with("//")
                && !v.contains('\\')
                && !v.chars().any(char::is_control) =>
        {
            v
        }
        _ => "/",
    }
}

fn normalized_username(username: &str) -> String {
    username.trim().to_ascii_lowercase()
}

fn session_cookie(cookie: &str, secure: bool, max_age: u32) -> String {
    let secure = if secure { "; Secure" } else { "" };
    format!("nyx_session={cookie}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}")
}

fn cookie_value(headers: &HeaderMap) -> Option<&str> {
    let raw = headers.get(header::COOKIE)?.to_str().ok()?;
    raw.split(';').map(str::trim).find_map(|part| {
        let (name, value) = part.split_once('=')?;
        (name == "nyx_session").then_some(value)
    })
}

async fn current_account(
    state: &StateData,
    headers: &HeaderMap,
) -> Result<Option<nyx::accounts::Account>, AppError> {
    let Some(cookie) = cookie_value(headers) else {
        return Ok(None);
    };
    let session = state.sessions.load(cookie).await?;
    let Some(session) = session else {
        return Ok(None);
    };
    let id = session
        .get::<i64>("account_id")
        .map_err(|error| AppError::new("invalid session data", error))?;
    let Some(id) = id else {
        return Ok(None);
    };
    let row = state
        .database
        .fetch_optional(
            "SELECT id, username, roles FROM nyx_accounts WHERE id = ?",
            &[Value::Integer(id)],
        )
        .await?
        .ok_or_else(|| AppError::new("account lookup missing", "session references no account"))?;
    let roles_text = text(&row, "roles").map_err(AppError::from)?;
    let roles: Vec<String> = serde_json::from_str(&roles_text)
        .map_err(|error| AppError::new("invalid account roles", error))?;
    Ok(Some(nyx::accounts::Account {
        id: integer(&row, "id").map_err(AppError::from)?,
        username: text(&row, "username").map_err(AppError::from)?,
        roles,
    }))
}

fn layout(title: &str, account: Option<&nyx::accounts::Account>, content: &str) -> Html<String> {
    let nav = if let Some(user) = account {
        format!(
            r#"<a href="/u/{}">{}</a><form method="post" action="/logout" style="display:inline"><button class="link">log out</button></form>"#,
            nyx::escape_html(&user.username),
            nyx::escape_html(&user.username)
        )
    } else {
        r#"<a href="/login">log in</a> <a href="/register">sign up</a>"#.to_string()
    };
    Html(format!(
        r#"<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{}</title><style>
body{{font:15px/1.45 system-ui,sans-serif;margin:0;background:#f2f5f5;color:#1c1c1c}}a{{color:#0b6b8a}}
header{{background:white;border-bottom:1px solid #d5dede;padding:.6em 1em;display:flex;gap:1em;align-items:center}}
.grow{{flex:1}}.logo{{font-weight:700;color:#0f766e;text-decoration:none;font-size:1.2em}}
main{{max-width:46em;margin:1em auto;padding:0 1em}}.post{{display:flex;gap:.8em;background:white;border:1px solid #d5dede;border-radius:6px;margin:.5em 0;padding:.6em}}
.votes{{display:flex;flex-direction:column;align-items:center;min-width:2.2em}}.votes button{{border:0;background:none;cursor:pointer;font-size:1em;color:#888;padding:0}}.votes button.on{{color:#0f766e}}
.meta{{color:#666;font-size:.85em}}.text{{white-space:pre-wrap;margin:.5em 0}}.comment{{margin:.5em 0;padding-left:.8em;border-left:2px solid #d5dede}}
form.card{{background:white;border:1px solid #d5dede;border-radius:6px;padding:1em;margin:1em 0;display:grid;gap:.5em}}
input,textarea{{font:inherit;padding:.4em;border:1px solid #bbb;border-radius:4px}}button{{font:inherit;padding:.35em .9em;border-radius:4px;border:1px solid #bbb;background:white;cursor:pointer}}button.link{{border:0;background:none;color:#0b6b8a;padding:0}}.error{{color:#b00020}}
</style></head><body><header><a class="logo" href="/">Corkboard</a><a href="/?sort=new">new</a><span class="grow"></span>{}</header><main>{}</main></body></html>"#,
        nyx::escape_html(title),
        nav,
        content
    ))
}

fn post_row(row: &sqlx::any::AnyRow) -> Result<PostSummary, AppError> {
    Ok(PostSummary {
        id: integer(row, "id").map_err(AppError::from)?,
        board: text(row, "board").map_err(AppError::from)?,
        username: text(row, "username").map_err(AppError::from)?,
        body: text(row, "body").map_err(AppError::from)?,
        title: text(row, "title").map_err(AppError::from)?,
        score: integer(row, "score").map_err(AppError::from)?,
        comments: integer(row, "comments").map_err(AppError::from)?,
        created: integer(row, "created").map_err(AppError::from)?,
    })
}

async fn vote_map(
    state: &StateData,
    account: Option<&nyx::accounts::Account>,
    kind: &str,
    ids: &[i64],
) -> Result<HashMap<i64, i64>, AppError> {
    let mut result = HashMap::new();
    let Some(account) = account else {
        return Ok(result);
    };
    if ids.is_empty() {
        return Ok(result);
    }
    let placeholders = std::iter::repeat_n("?", ids.len())
        .collect::<Vec<_>>()
        .join(",");
    let mut values = vec![Value::Integer(account.id), Value::Text(kind.to_string())];
    values.extend(ids.iter().copied().map(Value::Integer));
    let rows = state.database.fetch_all(
        &format!("SELECT target, value FROM rust_forum_votes WHERE user_id = ? AND kind = ? AND target IN ({placeholders})"),
        &values,
    ).await?;
    for row in rows {
        let target = integer(&row, "target").map_err(AppError::from)?;
        let value = integer(&row, "value").map_err(AppError::from)?;
        result.insert(target, value);
    }
    Ok(result)
}

fn vote_buttons(kind: &str, id: i64, score: i64, my_vote: i64, next: &str) -> String {
    format!(
        r#"<form class="votes" method="post" action="/vote"><input type="hidden" name="kind" value="{kind}"><input type="hidden" name="id" value="{id}"><input type="hidden" name="next" value="{}"><button name="direction" value="up" class="{}" title="upvote">▲</button><b>{score}</b><button name="direction" value="down" class="{}" title="downvote">▼</button></form>"#,
        nyx::escape_html(next),
        if my_vote == 1 { "on" } else { "" },
        if my_vote == -1 { "on" } else { "" }
    )
}

async fn home(
    State(state): State<Arc<StateData>>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
) -> impl IntoResponse {
    let account = match current_account(&state, &headers).await {
        Ok(account) => account,
        Err(error) => return error.into_response(),
    };
    let sort = if query.get("sort").map(String::as_str) == Some("new") {
        "new"
    } else {
        "hot"
    };
    let cache_key = format!("front:{sort}");
    let mut posts = match state.cache.get::<Vec<PostSummary>>(&cache_key).await {
        Ok(posts) => posts.unwrap_or_default(),
        Err(error) => return AppError::new("cache read failed", error).into_response(),
    };
    if posts.is_empty() {
        let rows = match state.database.fetch_all(
            "SELECT id, board, username, title, body, score, comments, created FROM rust_forum_posts ORDER BY id DESC LIMIT 200",
            &[],
        ).await {
            Ok(rows) => rows,
            Err(error) => return AppError::from(error).into_response(),
        };
        posts = match rows.iter().map(post_row).collect::<Result<Vec<_>, _>>() {
            Ok(posts) => posts,
            Err(error) => return error.into_response(),
        };
        if sort == "hot" {
            let nowv = match now() {
                Ok(value) => value as f64,
                Err(error) => return error.into_response(),
            };
            posts.sort_by(|a, b| {
                let ah =
                    (a.score as f64 + 1.0) / (((nowv - a.created as f64) / 3600.0 + 2.0).powf(1.5));
                let bh =
                    (b.score as f64 + 1.0) / (((nowv - b.created as f64) / 3600.0 + 2.0).powf(1.5));
                bh.partial_cmp(&ah).unwrap_or(std::cmp::Ordering::Equal)
            });
        }
        posts.truncate(30);
        if let Err(error) = state
            .cache
            .set(&cache_key, &posts, Duration::from_secs(10))
            .await
        {
            eprintln!("forum cache write failed for {cache_key}: {error}");
        }
    }
    let ids: Vec<i64> = posts.iter().map(|p| p.id).collect();
    let votes = match vote_map(&state, account.as_ref(), "post", &ids).await {
        Ok(votes) => votes,
        Err(error) => return error.into_response(),
    };
    let mut content = format!(
        "<h1>{}</h1><p class=\"meta\">Boards: ",
        if sort == "new" { "New" } else { "Hot" }
    );
    let boards = match state.database.fetch_all(
        "SELECT board, COUNT(*) AS posts FROM rust_forum_posts GROUP BY board ORDER BY posts DESC LIMIT 10",
        &[],
    ).await {
        Ok(rows) => rows,
        Err(error) => return AppError::from(error).into_response(),
    };
    for row in boards {
        let board = match text(&row, "board") {
            Ok(board) => board,
            Err(error) => return AppError::from(error).into_response(),
        };
        content.push_str(&format!(
            " <a href=\"/b/{}\">{}</a>",
            nyx::escape_html(&board),
            nyx::escape_html(&board)
        ));
    }
    content.push_str(" <a href=\"/b/general\">+ start posting</a></p>");
    let current = match now() {
        Ok(value) => value,
        Err(error) => return error.into_response(),
    };
    if posts.is_empty() {
        content.push_str("<p>Nothing here yet. Be the first: <a href=\"/b/general\">post on the general board</a>.</p>");
    } else {
        for post in posts {
            content.push_str(&format!(r#"<div class="post">{}<div><a href="/b/{}/{}"><b>{}</b></a><div class="meta">in <a href="/b/{}/">{}</a> by <a href="/u/{}">{}</a>, {}, {} comments</div></div></div>"#,
                vote_buttons("post", post.id, post.score, *votes.get(&post.id).unwrap_or(&0), "/"),
                nyx::escape_html(&post.board), post.id, nyx::escape_html(&post.title),
                nyx::escape_html(&post.board), nyx::escape_html(&post.board),
                nyx::escape_html(&post.username), nyx::escape_html(&post.username),
                time_ago(current, post.created), post.comments));
        }
    }
    layout("Corkboard", account.as_ref(), &content).into_response()
}

#[derive(Deserialize, Default)]
struct BoardForm {
    title: Option<String>,
    body: Option<String>,
}

async fn board(
    State(state): State<Arc<StateData>>,
    Path(board): Path<String>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if !valid_board(&board) {
        return layout(
            "Not found",
            None,
            "<h1>404</h1><p>Board names are 2-40 lowercase letters, digits or _</p>",
        )
        .into_response();
    }
    let account = match current_account(&state, &headers).await {
        Ok(account) => account,
        Err(error) => return error.into_response(),
    };
    let rows = match state.database.fetch_all(
        "SELECT id, board, username, title, body, score, comments, created FROM rust_forum_posts WHERE board = ? ORDER BY id DESC LIMIT 50",
        &[Value::Text(board.clone())],
    ).await {
        Ok(rows) => rows,
        Err(error) => return AppError::from(error).into_response(),
    };
    let posts: Vec<PostSummary> = match rows.iter().map(post_row).collect::<Result<Vec<_>, _>>() {
        Ok(posts) => posts,
        Err(error) => return error.into_response(),
    };
    let ids: Vec<i64> = posts.iter().map(|p| p.id).collect();
    let votes = match vote_map(&state, account.as_ref(), "post", &ids).await {
        Ok(votes) => votes,
        Err(error) => return error.into_response(),
    };
    let mut content = format!("<h1>{}</h1>", nyx::escape_html(&board));
    if account.is_some() {
        content.push_str(&format!(r#"<form class="card" method="post"><input name="title" placeholder="Title" maxlength="300" required><textarea name="body" rows="4" placeholder="Text (optional)"></textarea><button>Post to {}</button></form>"#, nyx::escape_html(&board)));
    } else {
        content.push_str(&format!(
            r#"<p><a href="/login?next=/b/{}">Log in</a> to post.</p>"#,
            nyx::escape_html(&board)
        ));
    }
    let current = match now() {
        Ok(value) => value,
        Err(error) => return error.into_response(),
    };
    for post in posts {
        content.push_str(&format!(r#"<div class="post">{}<div><a href="/b/{}/{}"><b>{}</b></a><div class="meta">by <a href="/u/{}">{}</a>, {}, {} comments</div></div></div>"#,
            vote_buttons("post", post.id, post.score, *votes.get(&post.id).unwrap_or(&0), &format!("/b/{}", post.board)),
            nyx::escape_html(&post.board), post.id, nyx::escape_html(&post.title),
            nyx::escape_html(&post.username), nyx::escape_html(&post.username),
            time_ago(current, post.created), post.comments));
    }
    layout(&format!("Board: {board}"), account.as_ref(), &content).into_response()
}

async fn board_post(
    State(state): State<Arc<StateData>>,
    Path(board): Path<String>,
    headers: HeaderMap,
    Form(form): Form<BoardForm>,
) -> impl IntoResponse {
    if !valid_board(&board) {
        return (
            StatusCode::NOT_FOUND,
            "Board names are 2-40 lowercase letters, digits or _",
        )
            .into_response();
    }
    let account = match current_account(&state, &headers).await {
        Ok(Some(account)) => account,
        Ok(None) => return Redirect::to("/login").into_response(),
        Err(error) => return error.into_response(),
    };
    let _limit = match state
        .limiter
        .check(
            &format!("post:{}", account.id),
            10,
            Duration::from_secs(600),
        )
        .await
    {
        Ok(result) if result.allowed => result,
        Ok(_) => return (StatusCode::TOO_MANY_REQUESTS, "Post rate limit reached").into_response(),
        Err(error) => return AppError::from(error).into_response(),
    };
    let title = form
        .title
        .unwrap_or_default()
        .trim()
        .chars()
        .take(300)
        .collect::<String>();
    if title.is_empty() {
        return (StatusCode::BAD_REQUEST, "A title is required").into_response();
    }
    let body = form
        .body
        .unwrap_or_default()
        .trim()
        .chars()
        .take(20_000)
        .collect::<String>();
    let timestamp = match now() {
        Ok(value) => value,
        Err(error) => return error.into_response(),
    };
    let row = state.database.fetch_optional(
        "INSERT INTO rust_forum_posts (board, user_id, username, title, body, score, comments, created)
         VALUES (?, ?, ?, ?, ?, 0, 0, ?) RETURNING id",
        &[Value::Text(board.clone()), Value::Integer(account.id), Value::Text(account.username),
          Value::Text(title), Value::Text(body), Value::Integer(timestamp)],
    ).await;
    match row {
        Ok(Some(row)) => {
            for key in ["front:hot", "front:new"] {
                if let Err(error) = state.cache.remove(key).await {
                    eprintln!("forum cache invalidation failed for {key}: {error}");
                }
            }
            let id = match integer(&row, "id") {
                Ok(id) => id,
                Err(error) => return AppError::from(error).into_response(),
            };
            Redirect::to(&format!("/b/{board}/{id}")).into_response()
        }
        Ok(None) => {
            AppError::new("post insert returned no row", "RETURNING id was empty").into_response()
        }
        Err(error) => AppError::from(error).into_response(),
    }
}

#[derive(Deserialize, Default)]
struct CommentForm {
    body: Option<String>,
    parent: Option<String>,
}

async fn post_page(
    State(state): State<Arc<StateData>>,
    Path((board, post_id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> impl IntoResponse {
    let account = match current_account(&state, &headers).await {
        Ok(account) => account,
        Err(error) => return error.into_response(),
    };
    let row = match state.database.fetch_optional(
        "SELECT id, board, username, title, body, score, comments, created FROM rust_forum_posts WHERE id = ? AND board = ?",
        &[Value::Integer(post_id), Value::Text(board.clone())],
    ).await {
        Ok(row) => row,
        Err(error) => return AppError::from(error).into_response(),
    };
    let Some(row) = row else {
        return layout(
            "Not found",
            account.as_ref(),
            "<h1>404</h1><p>Nothing here.</p>",
        )
        .into_response();
    };
    let post = match post_row(&row) {
        Ok(post) => post,
        Err(error) => return error.into_response(),
    };
    let post_votes = match vote_map(&state, account.as_ref(), "post", &[post_id]).await {
        Ok(votes) => votes,
        Err(error) => return error.into_response(),
    };
    let current = match now() {
        Ok(value) => value,
        Err(error) => return error.into_response(),
    };
    let mut content = format!(
        r#"<div class="post">{}<div><h2 style="margin:0">{}</h2><div class="meta">in <a href="/b/{}/">{}</a> by <a href="/u/{}">{}</a>, {}</div><div class="text">{}</div></div></div>"#,
        vote_buttons(
            "post",
            post.id,
            post.score,
            *post_votes.get(&post_id).unwrap_or(&0),
            &format!("/b/{}/{}", board, post_id)
        ),
        nyx::escape_html(&post.title),
        nyx::escape_html(&board),
        nyx::escape_html(&board),
        nyx::escape_html(&post.username),
        nyx::escape_html(&post.username),
        time_ago(current, post.created),
        nyx::escape_html(&post.body)
    );
    if account.is_some() {
        content.push_str(r#"<form class="card" method="post"><textarea name="body" rows="3" placeholder="What do you think?" required></textarea><button>Comment</button></form>"#);
    } else {
        content.push_str(&format!(
            r#"<p><a href="/login?next=/b/{}/{}/">Log in</a> to comment.</p>"#,
            nyx::escape_html(&board),
            post_id
        ));
    }
    content.push_str(&format!(r#"<div id="live-comments" data-post="{post_id}"></div><script>
const list=document.getElementById('live-comments');if(list){{const source=new EventSource('/events/{post_id}');source.addEventListener('post:{post_id}',e=>{{const c=JSON.parse(e.data);const box=document.createElement('div');box.className='comment';const meta=document.createElement('div');meta.className='meta';meta.textContent=c.user+', just now';const text=document.createElement('div');text.className='text';text.textContent=c.body;box.append(meta,text);list.prepend(box)}})}}
</script>"#));
    let rows = match state.database.fetch_all(
        "SELECT id, post_id, COALESCE(parent_id, 0) AS parent_id, username, body, score, created FROM rust_forum_comments WHERE post_id = ? ORDER BY score DESC, id LIMIT 500",
        &[Value::Integer(post_id)],
    ).await {
        Ok(rows) => rows,
        Err(error) => return AppError::from(error).into_response(),
    };
    let mut comments: Vec<Comment> = Vec::new();
    for row in rows {
        let id = match integer(&row, "id") {
            Ok(v) => v,
            Err(error) => return AppError::from(error).into_response(),
        };
        let comment_post_id = match integer(&row, "post_id") {
            Ok(v) => v,
            Err(error) => return AppError::from(error).into_response(),
        };
        let parent_value = match integer(&row, "parent_id") {
            Ok(v) => v,
            Err(error) => return AppError::from(error).into_response(),
        };
        comments.push(Comment {
            id,
            post_id: comment_post_id,
            parent_id: (parent_value != 0).then_some(parent_value),
            username: match text(&row, "username") {
                Ok(v) => v,
                Err(error) => return AppError::from(error).into_response(),
            },
            body: match text(&row, "body") {
                Ok(v) => v,
                Err(error) => return AppError::from(error).into_response(),
            },
            score: match integer(&row, "score") {
                Ok(v) => v,
                Err(error) => return AppError::from(error).into_response(),
            },
            created: match integer(&row, "created") {
                Ok(v) => v,
                Err(error) => return AppError::from(error).into_response(),
            },
        });
    }
    let ids: Vec<i64> = comments.iter().map(|c| c.id).collect();
    let comment_votes = match vote_map(&state, account.as_ref(), "comment", &ids).await {
        Ok(votes) => votes,
        Err(error) => return error.into_response(),
    };
    let mut replies: HashMap<Option<i64>, Vec<Comment>> = HashMap::new();
    for comment in comments {
        replies.entry(comment.parent_id).or_default().push(comment);
    }
    let render_context = CommentRenderContext {
        account: account.as_ref(),
        replies: &replies,
        board: &board,
        post_id,
        votes: &comment_votes,
        current,
    };
    content.push_str(&render_comments(&render_context, None, 0));
    layout(&post.title, account.as_ref(), &content).into_response()
}

async fn post_comment(
    State(state): State<Arc<StateData>>,
    Path((board, post_id)): Path<(String, i64)>,
    headers: HeaderMap,
    Form(form): Form<CommentForm>,
) -> impl IntoResponse {
    let account = match current_account(&state, &headers).await {
        Ok(Some(account)) => account,
        Ok(None) => {
            return Redirect::to(&format!("/login?next=/b/{board}/{post_id}")).into_response()
        }
        Err(error) => return error.into_response(),
    };
    let _limit = match state
        .limiter
        .check(
            &format!("comment:{}", account.id),
            30,
            Duration::from_secs(600),
        )
        .await
    {
        Ok(result) if result.allowed => result,
        Ok(_) => {
            return (StatusCode::TOO_MANY_REQUESTS, "Comment rate limit reached").into_response()
        }
        Err(error) => return AppError::from(error).into_response(),
    };
    let post = state
        .database
        .fetch_optional(
            "SELECT id FROM rust_forum_posts WHERE id = ? AND board = ?",
            &[Value::Integer(post_id), Value::Text(board.clone())],
        )
        .await;
    let post = match post {
        Ok(post) => post,
        Err(error) => return AppError::from(error).into_response(),
    };
    if post.is_none() {
        return (StatusCode::NOT_FOUND, "Post not found").into_response();
    }
    let parent = match form.parent.as_deref().map(str::trim) {
        None | Some("") => None,
        Some(value) => match value.parse::<i64>() {
            Ok(id) if id > 0 => Some(id),
            Ok(_) => {
                return (StatusCode::BAD_REQUEST, "Malformed parent comment ID").into_response()
            }
            Err(_) => {
                return (StatusCode::BAD_REQUEST, "Malformed parent comment ID").into_response()
            }
        },
    };
    if let Some(parent_id) = parent {
        let valid = state
            .database
            .fetch_optional(
                "SELECT id FROM rust_forum_comments WHERE id = ? AND post_id = ?",
                &[Value::Integer(parent_id), Value::Integer(post_id)],
            )
            .await;
        let valid = match valid {
            Ok(valid) => valid,
            Err(error) => return AppError::from(error).into_response(),
        };
        if valid.is_none() {
            return (StatusCode::BAD_REQUEST, "Unknown parent comment").into_response();
        }
    }
    let body = form
        .body
        .unwrap_or_default()
        .trim()
        .chars()
        .take(5000)
        .collect::<String>();
    if body.is_empty() {
        return (StatusCode::BAD_REQUEST, "Write something first").into_response();
    }
    let timestamp = match now() {
        Ok(value) => value,
        Err(error) => return error.into_response(),
    };
    let row = state.database.fetch_optional(
        "INSERT INTO rust_forum_comments (post_id, parent_id, user_id, username, body, score, created)
         VALUES (?, ?, ?, ?, ?, 0, ?) RETURNING id",
        &[Value::Integer(post_id), parent.map(Value::Integer).unwrap_or(Value::Null),
          Value::Integer(account.id), Value::Text(account.username.clone()), Value::Text(body.clone()), Value::Integer(timestamp)],
    ).await;
    match row {
        Ok(Some(row)) => {
            let id = match integer(&row, "id") {
                Ok(id) => id,
                Err(error) => return AppError::from(error).into_response(),
            };
            if let Err(error) = state
                .database
                .execute(
                    "UPDATE rust_forum_posts SET comments = comments + 1 WHERE id = ?",
                    &[Value::Integer(post_id)],
                )
                .await
            {
                eprintln!("forum comment count update failed for post {post_id}: {error}");
                return (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "Could not update comment count",
                )
                    .into_response();
            }
            let payload = serde_json::json!({"id": id, "parent": parent, "user": account.username, "body": body});
            if let Err(error) = state
                .events
                .publish(&format!("post:{post_id}"), &payload)
                .await
            {
                eprintln!("forum live event publish failed for post {post_id}: {error}");
                return (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "Could not publish live comment",
                )
                    .into_response();
            }
            Redirect::to(&format!("/b/{board}/{post_id}")).into_response()
        }
        Ok(None) => AppError::new("comment insert returned no row", "RETURNING id was empty")
            .into_response(),
        Err(error) => AppError::from(error).into_response(),
    }
}

#[derive(Deserialize, Default)]
struct RegisterForm {
    username: Option<String>,
    password: Option<String>,
}

async fn register_get(
    State(state): State<Arc<StateData>>,
    headers: HeaderMap,
) -> impl IntoResponse {
    let account = match current_account(&state, &headers).await {
        Ok(account) => account,
        Err(error) => return error.into_response(),
    };
    layout(
        "Sign up",
        account.as_ref(),
        r#"<h1>Sign up</h1><form class="card" method="post"><input name="username" placeholder="username" required minlength="3" maxlength="32"><input name="password" type="password" placeholder="password (8+ characters)" required minlength="8"><button>Create account</button></form>"#,
    )
    .into_response()
}

async fn register_post(
    State(state): State<Arc<StateData>>,
    _headers: HeaderMap,
    Form(form): Form<RegisterForm>,
) -> impl IntoResponse {
    let username = form.username.unwrap_or_default();
    let password = form.password.unwrap_or_default();
    match state.accounts.register(&username, &password).await {
        Ok(account) => {
            let mut session = Session::new();
            if let Err(error) = session.set("account_id", account.id) {
                return AppError::from(error).into_response();
            }
            match state.sessions.save(session).await {
                Ok((_, cookie)) => (
                    [(
                        header::SET_COOKIE,
                        session_cookie(&cookie, state.cookie_secure, 604800),
                    )],
                    Redirect::to("/"),
                ).into_response(),
                Err(error) => AppError::from(error).into_response(),
            }
        }
        Err(AccountError::InvalidUsername) => layout("Sign up", None, "<h1>Sign up</h1><p class=\"error\">Username must be 3-32 lowercase letters, digits, underscores, or hyphens</p>").into_response(),
        Err(AccountError::WeakPassword) => layout("Sign up", None, "<h1>Sign up</h1><p class=\"error\">Password must be at least 8 characters</p>").into_response(),
        Err(AccountError::AlreadyExists) => layout("Sign up", None, "<h1>Sign up</h1><p class=\"error\">An account with that username already exists</p>").into_response(),
        Err(error) => AppError::from(error).into_response(),
    }
}

#[derive(Deserialize, Default)]
struct LoginForm {
    username: Option<String>,
    password: Option<String>,
    next: Option<String>,
}

async fn login_get(
    State(state): State<Arc<StateData>>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
) -> impl IntoResponse {
    let account = match current_account(&state, &headers).await {
        Ok(account) => account,
        Err(error) => return error.into_response(),
    };
    let next = local_address(query.get("next").map(String::as_str));
    let content = format!(
        r#"<h1>Log in</h1><form class="card" method="post"><input type="hidden" name="next" value="{}"><input name="username" placeholder="username" required><input name="password" type="password" placeholder="password" required><button>Log in</button></form>"#,
        nyx::escape_html(next)
    );
    layout("Log in", account.as_ref(), &content).into_response()
}

async fn login_post(
    State(state): State<Arc<StateData>>,
    Form(form): Form<LoginForm>,
) -> impl IntoResponse {
    let username = form.username.unwrap_or_default();
    let password = form.password.unwrap_or_default();
    let next = local_address(form.next.as_deref()).to_string();
    let normalized = normalized_username(&username);
    let _limit = match state
        .limiter
        .check(&format!("login:{normalized}"), 10, Duration::from_secs(300))
        .await
    {
        Ok(result) if result.allowed => result,
        Ok(_) => {
            return (StatusCode::TOO_MANY_REQUESTS, "Login rate limit reached").into_response()
        }
        Err(error) => {
            eprintln!("forum login rate-limit store failed for {normalized}: {error}");
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                "Could not verify login rate limit",
            )
                .into_response();
        }
    };
    match state.accounts.authenticate(&username, &password).await {
        Ok(Some(account)) => {
            let mut session = Session::new();
            if let Err(error) = session.set("account_id", account.id) {
                return AppError::from(error).into_response();
            }
            match state.sessions.save(session).await {
                Ok((_, cookie)) => (
                    [(
                        header::SET_COOKIE,
                        session_cookie(&cookie, state.cookie_secure, 604800),
                    )],
                    Redirect::to(&next),
                )
                    .into_response(),
                Err(error) => AppError::from(error).into_response(),
            }
        }
        Ok(None) => layout(
            "Log in",
            None,
            "<h1>Log in</h1><p class=\"error\">Wrong username or password</p>",
        )
        .into_response(),
        Err(error) => AppError::from(error).into_response(),
    }
}

async fn logout(State(state): State<Arc<StateData>>, headers: HeaderMap) -> impl IntoResponse {
    if let Some(cookie) = cookie_value(&headers) {
        if let Err(error) = state.sessions.delete(cookie).await {
            eprintln!("forum session deletion failed: {error}");
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                "Could not delete session",
            )
                .into_response();
        }
    }
    (
        [(
            header::SET_COOKIE,
            session_cookie("", state.cookie_secure, 0),
        )],
        Redirect::to("/"),
    )
        .into_response()
}

#[derive(Deserialize, Default)]
struct VoteForm {
    kind: Option<String>,
    id: Option<String>,
    direction: Option<String>,
    next: Option<String>,
}

async fn vote(
    State(state): State<Arc<StateData>>,
    headers: HeaderMap,
    Form(form): Form<VoteForm>,
) -> impl IntoResponse {
    let account = match current_account(&state, &headers).await {
        Ok(Some(account)) => account,
        Ok(None) => return Redirect::to("/login").into_response(),
        Err(error) => return error.into_response(),
    };
    let kind = form.kind.unwrap_or_default();
    if kind != "post" && kind != "comment" {
        return (StatusCode::BAD_REQUEST, "Invalid vote target").into_response();
    }
    let direction = form.direction.unwrap_or_default();
    let new_value = match direction.as_str() {
        "up" => 1,
        "down" => -1,
        _ => return (StatusCode::BAD_REQUEST, "Invalid vote").into_response(),
    };
    let target = match form.id.as_deref().and_then(|v| v.parse::<i64>().ok()) {
        Some(id) if id > 0 => id,
        _ => return (StatusCode::BAD_REQUEST, "Invalid target").into_response(),
    };
    let _limit = match state
        .limiter
        .check(&format!("vote:{}", account.id), 60, Duration::from_secs(60))
        .await
    {
        Ok(result) if result.allowed => result,
        Ok(_) => return (StatusCode::TOO_MANY_REQUESTS, "Vote rate limit reached").into_response(),
        Err(error) => return AppError::from(error).into_response(),
    };
    let old_row = state
        .database
        .fetch_optional(
            "SELECT value FROM rust_forum_votes WHERE user_id = ? AND kind = ? AND target = ?",
            &[
                Value::Integer(account.id),
                Value::Text(kind.clone()),
                Value::Integer(target),
            ],
        )
        .await;
    let old_row = match old_row {
        Ok(row) => row,
        Err(error) => return AppError::from(error).into_response(),
    };
    let old = match old_row {
        Some(row) => match integer(&row, "value") {
            Ok(value) => Some(value),
            Err(error) => return AppError::from(error).into_response(),
        },
        None => None,
    };
    let result = if old == Some(new_value) {
        state
            .database
            .execute(
                "DELETE FROM rust_forum_votes WHERE user_id = ? AND kind = ? AND target = ?",
                &[
                    Value::Integer(account.id),
                    Value::Text(kind.clone()),
                    Value::Integer(target),
                ],
            )
            .await
    } else {
        state
            .database
            .execute(
                "INSERT INTO rust_forum_votes (user_id, kind, target, value) VALUES (?, ?, ?, ?)
             ON CONFLICT(user_id, kind, target) DO UPDATE SET value = excluded.value",
                &[
                    Value::Integer(account.id),
                    Value::Text(kind.clone()),
                    Value::Integer(target),
                    Value::Integer(new_value),
                ],
            )
            .await
    };
    if let Err(error) = result {
        return AppError::from(error).into_response();
    }
    let table = if kind == "post" {
        "rust_forum_posts"
    } else {
        "rust_forum_comments"
    };
    let statement = format!(
        "UPDATE {table} SET score = (SELECT COALESCE(SUM(value), 0) FROM rust_forum_votes WHERE kind = ? AND target = ?) WHERE id = ?"
    );
    if let Err(error) = state
        .database
        .execute(
            &statement,
            &[
                Value::Text(kind.clone()),
                Value::Integer(target),
                Value::Integer(target),
            ],
        )
        .await
    {
        eprintln!("forum vote score update failed for {kind} {target}: {error}");
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            "Could not update vote score",
        )
            .into_response();
    }
    if kind == "post" {
        for key in ["front:hot", "front:new"] {
            if let Err(error) = state.cache.remove(key).await {
                eprintln!("forum cache invalidation failed for {key}: {error}");
            }
        }
    }
    Redirect::to(local_address(form.next.as_deref())).into_response()
}

async fn profile(
    State(state): State<Arc<StateData>>,
    Path(name): Path<String>,
    headers: HeaderMap,
) -> impl IntoResponse {
    let account = match current_account(&state, &headers).await {
        Ok(account) => account,
        Err(error) => return error.into_response(),
    };
    let row = match state
        .database
        .fetch_optional(
            "SELECT id, username FROM nyx_accounts WHERE lower(username) = ?",
            &[Value::Text(name.to_lowercase())],
        )
        .await
    {
        Ok(row) => row,
        Err(error) => return AppError::from(error).into_response(),
    };
    let Some(row) = row else {
        return layout(
            "Not found",
            account.as_ref(),
            "<h1>404</h1><p>No such user</p>",
        )
        .into_response();
    };
    let id = match integer(&row, "id") {
        Ok(id) => id,
        Err(error) => return AppError::from(error).into_response(),
    };
    let username = match text(&row, "username") {
        Ok(username) => username,
        Err(error) => return AppError::from(error).into_response(),
    };
    let post_points_row = state
        .database
        .fetch_optional(
            "SELECT COALESCE(SUM(score), 0) AS points FROM rust_forum_posts WHERE user_id = ?",
            &[Value::Integer(id)],
        )
        .await;
    let post_points_row = match post_points_row {
        Ok(row) => row,
        Err(error) => return AppError::from(error).into_response(),
    };
    let post_points_row = match post_points_row {
        Some(row) => row,
        None => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                "Could not read post karma",
            )
                .into_response()
        }
    };
    let post_points = match integer(&post_points_row, "points") {
        Ok(value) => value,
        Err(error) => return AppError::from(error).into_response(),
    };
    let comment_points_row = state
        .database
        .fetch_optional(
            "SELECT COALESCE(SUM(score), 0) AS points FROM rust_forum_comments WHERE user_id = ?",
            &[Value::Integer(id)],
        )
        .await;
    let comment_points_row = match comment_points_row {
        Ok(row) => row,
        Err(error) => return AppError::from(error).into_response(),
    };
    let comment_points_row = match comment_points_row {
        Some(row) => row,
        None => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                "Could not read comment karma",
            )
                .into_response()
        }
    };
    let comment_points = match integer(&comment_points_row, "points") {
        Ok(value) => value,
        Err(error) => return AppError::from(error).into_response(),
    };
    let posts = match state.database.fetch_all(
        "SELECT id, board, title, score, created FROM rust_forum_posts WHERE user_id = ? ORDER BY id DESC LIMIT 30",
        &[Value::Integer(id)],
    ).await {
        Ok(rows) => rows,
        Err(error) => return AppError::from(error).into_response(),
    };
    let mut content = format!(
        "<h1>{}</h1><p class=\"meta\">{} karma</p>",
        nyx::escape_html(&username),
        post_points + comment_points
    );
    let current = match now() {
        Ok(value) => value,
        Err(error) => return error.into_response(),
    };
    for row in posts {
        let board = match text(&row, "board") {
            Ok(value) => value,
            Err(error) => return AppError::from(error).into_response(),
        };
        let title = match text(&row, "title") {
            Ok(value) => value,
            Err(error) => return AppError::from(error).into_response(),
        };
        let post_id = match integer(&row, "id") {
            Ok(value) => value,
            Err(error) => return AppError::from(error).into_response(),
        };
        let score = match integer(&row, "score") {
            Ok(value) => value,
            Err(error) => return AppError::from(error).into_response(),
        };
        let created = match integer(&row, "created") {
            Ok(value) => value,
            Err(error) => return AppError::from(error).into_response(),
        };
        content.push_str(&format!(r#"<div class="post"><div><a href="/b/{}/{post_id}"><b>{}</b></a><div class="meta">in {}, {} points, {}</div></div></div>"#,
            nyx::escape_html(&board), nyx::escape_html(&title), nyx::escape_html(&board), score, time_ago(current, created)));
    }
    layout(&username, account.as_ref(), &content).into_response()
}

async fn events(
    State(state): State<Arc<StateData>>,
    Path(post_id): Path<i64>,
    headers: HeaderMap,
) -> impl IntoResponse {
    let after = match headers.get("last-event-id") {
        None => 0,
        Some(value) => match value.to_str() {
            Ok(text) => match text.parse::<i64>() {
                Ok(value) => value,
                Err(_) => {
                    return (StatusCode::BAD_REQUEST, "Invalid Last-Event-ID").into_response()
                }
            },
            Err(_) => return (StatusCode::BAD_REQUEST, "Invalid Last-Event-ID").into_response(),
        },
    };
    state
        .events
        .sse(format!("post:{post_id}"), after)
        .into_response()
}

async fn schema(database: &Database) -> Result<(), Box<dyn std::error::Error>> {
    let id_type = match database.kind() {
        DatabaseKind::Sqlite => "INTEGER PRIMARY KEY AUTOINCREMENT",
        DatabaseKind::Postgres => "BIGSERIAL PRIMARY KEY",
    };
    database
        .execute(
            &format!(
                "CREATE TABLE IF NOT EXISTS rust_forum_posts (
        id {id_type}, board TEXT NOT NULL, user_id BIGINT NOT NULL, username TEXT NOT NULL,
        title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', score BIGINT NOT NULL DEFAULT 0,
        comments BIGINT NOT NULL DEFAULT 0, created BIGINT NOT NULL
    )"
            ),
            &[],
        )
        .await?;
    database.execute(&format!("CREATE TABLE IF NOT EXISTS rust_forum_comments (
        id {id_type}, post_id BIGINT NOT NULL, parent_id BIGINT, user_id BIGINT NOT NULL,
        username TEXT NOT NULL, body TEXT NOT NULL, score BIGINT NOT NULL DEFAULT 0, created BIGINT NOT NULL
    )"), &[]).await?;
    database
        .execute(
            "CREATE TABLE IF NOT EXISTS rust_forum_votes (
        user_id BIGINT NOT NULL, kind TEXT NOT NULL, target BIGINT NOT NULL, value BIGINT NOT NULL,
        UNIQUE(user_id, kind, target)
    )",
            &[],
        )
        .await?;
    Ok(())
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
                    "NYX_SESSION_SECRET is required and must be at least 32 bytes",
                ))
            }
        }
    }
}

fn main() -> std::io::Result<()> {
    let runtime = nyx::tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()?;
    runtime.block_on(async {
        let session_secret = session_secret()?;
        let cookie_secure = std::env::var("NYX_COOKIE_SECURE")
            .map(|value| value.eq_ignore_ascii_case("true"))
            .unwrap_or(false)
            || std::env::var_os("NYX_TLS_CERT").is_some();
        let postgres = std::env::var("DATABASE_URL").ok();
        let database = Database::connect(postgres.as_deref(), "corkboard.db", false)
            .await
            .map_err(std::io::Error::other)?;
        schema(&database)
            .await
            .map_err(|e| std::io::Error::other(e.to_string()))?;
        let accounts = Accounts::new(database.clone())
            .await
            .map_err(std::io::Error::other)?;
        let sessions = SessionStore::new(
            database.clone(),
            session_secret,
            Duration::from_secs(604800),
        )
        .await
        .map_err(std::io::Error::other)?;
        let cache = CacheStore::new(database.clone())
            .await
            .map_err(std::io::Error::other)?;
        let limiter = RateLimiter::new(database.clone())
            .await
            .map_err(std::io::Error::other)?;
        let event_bus = EventBus::new(database.clone())
            .await
            .map_err(std::io::Error::other)?;
        let state = Arc::new(StateData {
            database,
            accounts,
            sessions,
            cache,
            limiter,
            events: event_bus,
            cookie_secure,
        });
        let metrics_database = state.database.clone();
        let router = nyx::Router::new()
            .route("/", get(home))
            .route("/b/{board}", get(board).post(board_post))
            .route("/b/{board}/{post_id}", get(post_page).post(post_comment))
            .route("/u/{name}", get(profile))
            .route("/vote", post(vote))
            .route("/register", get(register_get).post(register_post))
            .route("/login", get(login_get).post(login_post))
            .route("/logout", post(logout))
            .route("/events/{post_id}", get(events))
            .with_state(state);
        App::from_router(router)
            .with_compression()
            .with_metrics_and_database(metrics_database)
            .run_async()
            .await
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn board_names_and_local_redirects_are_safe() {
        assert!(valid_board("general"));
        assert!(valid_board("rust_2"));
        assert!(!valid_board("x"));
        assert!(!valid_board("../x"));
        assert_eq!(local_address(Some("//evil.example")), "/");
        assert_eq!(
            local_address(Some("/\r\nLocation: https://evil.example")),
            "/"
        );
        assert_eq!(local_address(Some("/\\evil.example")), "/");
        assert_eq!(local_address(Some("/b/general")), "/b/general");
    }

    #[test]
    fn html_escape_handles_user_text() {
        assert_eq!(
            nyx::escape_html("<script>&\"'"),
            "&lt;script&gt;&amp;&quot;&#x27;"
        );
    }

    #[tokio::test]
    async fn schema_and_accounts_initialize_in_sqlite() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        schema(&database).await.unwrap();
        let accounts = Accounts::new(database.clone()).await.unwrap();
        accounts
            .register("forum_user", "correct horse battery")
            .await
            .unwrap();
        assert!(Accounts::new(database).await.is_ok());
    }

    #[test]
    fn username_normalization_is_consistent() {
        assert_eq!(normalized_username("  Ada_User  "), "ada_user");
    }

    #[test]
    fn secure_cookies_include_secure_attribute() {
        let cookie = session_cookie("abc", true, 604800);
        assert!(cookie.contains("; Secure"));
        assert!(cookie.contains("HttpOnly"));
    }
}
