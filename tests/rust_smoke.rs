use flate2::read::GzDecoder;
use reqwest::{
    blocking::{multipart, Client, Response},
    header::{ACCEPT_ENCODING, COOKIE, LOCATION, SET_COOKIE},
    redirect::Policy,
};
use serde_json::Value;
use std::{
    env, fs,
    io::{BufRead, BufReader, Read},
    net::TcpListener,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};
use tungstenite::{
    client::IntoClientRequest,
    http::{header::ORIGIN, HeaderValue as WsHeaderValue},
    Message,
};
use uuid::Uuid;

const NYX: &str = env!("CARGO_BIN_EXE_nyx");
const SESSION_SECRET: &str = "Rust smoke tests use a sufficiently long session key";

struct TestServer {
    child: Option<Child>,
    client: Client,
    port: u16,
    root: PathBuf,
}

impl Drop for TestServer {
    fn drop(&mut self) {
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn workspace() -> &'static Path {
    Path::new(env!("CARGO_MANIFEST_DIR"))
}

fn host_target() -> String {
    let target_os = match env::consts::OS {
        "linux" => "unknown-linux-gnu",
        "macos" => "apple-darwin",
        "windows" => "pc-windows-msvc",
        other => panic!("unsupported smoke-test target OS: {other}"),
    };
    format!("{}-{target_os}", env::consts::ARCH)
}

fn temp_dir(label: &str) -> PathBuf {
    let path = env::temp_dir().join(format!("nyx-{label}-{}", Uuid::new_v4()));
    fs::create_dir_all(&path).unwrap();
    path
}

fn port() -> u16 {
    let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
    listener.local_addr().unwrap().port()
}

fn binary_path(root: &Path, name: &str) -> PathBuf {
    #[cfg(windows)]
    {
        root.join(name).with_extension("exe")
    }
    #[cfg(not(windows))]
    {
        root.join(name)
    }
}

fn start_server(project: &str, name: &str, video_data: bool) -> TestServer {
    let root = temp_dir(name);
    let binary = binary_path(&root, name);
    let project_path = workspace().join("examples").join(project);
    let target_dir = env::var_os("CARGO_TARGET_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| workspace().join("target"));
    let build = Command::new(NYX)
        .arg("build")
        .arg(project_path)
        .arg("--output")
        .arg(&binary)
        .current_dir(workspace())
        .env("CARGO_TARGET_DIR", target_dir)
        .output()
        .unwrap();
    assert!(
        build.status.success(),
        "could not build {project}:\n{}{}",
        String::from_utf8_lossy(&build.stdout),
        String::from_utf8_lossy(&build.stderr)
    );

    let port = port();
    let mut command = Command::new(binary);
    command
        .current_dir(&root)
        .env("NYX_HOST", "127.0.0.1")
        .env("NYX_PORT", port.to_string())
        .env("NYX_SESSION_SECRET", SESSION_SECRET)
        .env("NYX_COOKIE_SECURE", "true")
        .env_remove("DATABASE_URL")
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    if video_data {
        command.env("VIDEO_DATA", root.join("video-data"));
    }
    let child = command.spawn().unwrap();
    let client = Client::builder()
        .redirect(Policy::none())
        .timeout(Duration::from_secs(8))
        .build()
        .unwrap();
    let mut server = TestServer {
        child: Some(child),
        client,
        port,
        root,
    };
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if let Some(status) = server.child.as_mut().unwrap().try_wait().unwrap() {
            panic!("{} server exited before becoming ready: {status}", project);
        }
        if server.client.get(server.url("/")).send().is_ok() {
            break;
        }
        assert!(Instant::now() < deadline, "{project} server did not start");
        thread::sleep(Duration::from_millis(25));
    }
    server
}

impl TestServer {
    fn url(&self, path: &str) -> String {
        format!("http://127.0.0.1:{}{path}", self.port)
    }

    fn get(&self, path: &str) -> Response {
        self.client.get(self.url(path)).send().unwrap()
    }

    fn post_form(&self, path: &str, fields: &[(&str, &str)], cookie: Option<&str>) -> Response {
        let mut request = self.client.post(self.url(path)).form(fields);
        if let Some(cookie) = cookie {
            request = request.header(COOKIE, cookie);
        }
        request.send().unwrap()
    }
}

fn cookie(response: &Response) -> String {
    response
        .headers()
        .get(SET_COOKIE)
        .unwrap()
        .to_str()
        .unwrap()
        .split(';')
        .next()
        .unwrap()
        .to_string()
}

fn run_smoke_suite() {
    cli_and_native_app();
    metrics_app();
    site_app();
    forum_app();
    video_app();
}

fn cli_and_native_app() {
    let version = Command::new(NYX).arg("--version").output().unwrap();
    assert!(version.status.success());
    assert!(String::from_utf8_lossy(&version.stdout).contains(env!("CARGO_PKG_VERSION")));

    let root = temp_dir("rust-init");
    let project = root.join("starter");
    let init = Command::new(NYX)
        .arg("--init")
        .arg(&project)
        .output()
        .unwrap();
    assert!(
        init.status.success(),
        "{}",
        String::from_utf8_lossy(&init.stderr)
    );
    assert!(project.join("Cargo.toml").is_file());
    assert!(project.join("nyx-runtime/src/database.rs").is_file());
    let output = binary_path(&root, "starter-app");
    let build = Command::new(NYX)
        .arg("build")
        .arg(&project)
        .arg("--target")
        .arg(host_target())
        .arg("--output")
        .arg(&output)
        .current_dir(workspace())
        .env(
            "CARGO_TARGET_DIR",
            env::var_os("CARGO_TARGET_DIR")
                .map(PathBuf::from)
                .unwrap_or_else(|| workspace().join("target")),
        )
        .output()
        .unwrap();
    assert!(
        build.status.success(),
        "starter build failed:\n{}{}",
        String::from_utf8_lossy(&build.stdout),
        String::from_utf8_lossy(&build.stderr)
    );
    assert!(output.is_file());

    let legacy = root.join("legacy.nyx");
    fs::write(&legacy, "<application name='legacy' />").unwrap();
    let rejected = Command::new(NYX)
        .arg("build")
        .arg(&legacy)
        .output()
        .unwrap();
    assert!(!rejected.status.success());
    assert!(
        String::from_utf8_lossy(&rejected.stderr).contains("Nyx apps use Rust Cargo projects now")
    );
    fs::remove_dir_all(root).unwrap();

    let server = start_server("rust_native", "native", false);
    let response = server.get("/hello/%3Cscript%3E");
    assert_eq!(response.status(), 200);
    let body = response.text().unwrap();
    assert!(body.contains("Hello, &lt;script&gt;!"));
    assert!(!body.contains("<script>"));

    let response = server
        .client
        .get(server.url("/large"))
        .header(ACCEPT_ENCODING, "gzip")
        .send()
        .unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers().get("content-encoding").unwrap(), "gzip");
    let compressed = response.bytes().unwrap();
    let mut decoded = String::new();
    GzDecoder::new(compressed.as_ref())
        .read_to_string(&mut decoded)
        .unwrap();
    assert!(decoded.contains("compression test"));

    let small = multipart::Form::new().part(
        "file",
        multipart::Part::bytes(b"small upload".to_vec())
            .file_name("../../clip.mp4")
            .mime_str("video/mp4")
            .unwrap(),
    );
    let response = server
        .client
        .post(server.url("/upload"))
        .multipart(small)
        .send()
        .unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(response.text().unwrap(), "clip.mp4|12");
    let uploads = fs::read_dir(server.root.join("uploads"))
        .unwrap()
        .map(Result::unwrap)
        .collect::<Vec<_>>();
    assert_eq!(uploads.len(), 1);
    assert_eq!(fs::read(uploads[0].path()).unwrap(), b"small upload");

    let too_large = multipart::Form::new().part(
        "file",
        multipart::Part::bytes(vec![b'x'; 1_000_001]).file_name("large.bin"),
    );
    assert_eq!(
        server
            .client
            .post(server.url("/upload"))
            .multipart(too_large)
            .send()
            .unwrap()
            .status(),
        413
    );
    assert_eq!(
        fs::read_dir(server.root.join("uploads")).unwrap().count(),
        1
    );
    assert_eq!(server.get("/health").status(), 200);

    let metrics: Value = server.get("/metrics").json().unwrap();
    assert!(metrics["http"]["in_flight"].as_u64().unwrap() >= 1);
    assert!(metrics["system"]["pid"].as_u64().unwrap() > 0);
    assert_eq!(metrics["history"]["seconds"], 60);
    assert!(server
        .get("/metrics?format=prometheus")
        .text()
        .unwrap()
        .contains("nyx_http_requests_total"));
}

fn metrics_app() {
    let server = start_server("rust_metrics", "metrics", false);
    assert!(server
        .get("/")
        .text()
        .unwrap()
        .contains("Generate demo traffic"));
    assert_eq!(server.get("/work/fast").status(), 200);
    assert_eq!(server.get("/work/database").status(), 200);
    assert_eq!(server.get("/work/missing").status(), 404);
    assert_eq!(server.get("/work/error").status(), 500);

    let metrics: Value = server.get("/metrics").json().unwrap();
    assert!(metrics["status_codes"]["200"].as_u64().unwrap() >= 2);
    assert!(metrics["status_codes"]["404"].as_u64().unwrap() >= 1);
    assert!(metrics["status_codes"]["500"].as_u64().unwrap() >= 1);
    assert!(metrics["database"]["queries_total"].as_u64().unwrap() > 0);
    assert_eq!(metrics["database"]["kind"], "sqlite");
    assert_eq!(metrics["database"]["reachable"], true);
    assert!(metrics["database"]["ping_ms"].is_number());

    let cluster: Value = server.get("/metrics?show=cluster").json().unwrap();
    assert_eq!(cluster["cluster"]["processes"], 1);
    let prometheus = server.get("/metrics?format=prometheus").text().unwrap();
    assert!(prometheus.contains("nyx_http_status_total{code=\"500\"}"));
    assert!(prometheus.contains("nyx_database_reachable 1"));
}

fn site_app() {
    let server = start_server("rust_site", "site", false);
    let response = server.get("/?name=%3Cimg%3E");
    assert_eq!(response.status(), 200);
    let body = response.text().unwrap();
    assert!(body.contains("Hello &lt;img&gt;!"));
    assert!(!body.contains("<img>"));

    let response = server.get("/counter");
    assert_eq!(response.status(), 200);
    let counter_cookie = cookie(&response);
    assert!(response.text().unwrap().contains(">1</strong>"));
    let response = server
        .client
        .get(server.url("/counter"))
        .header(COOKIE, &counter_cookie)
        .send()
        .unwrap();
    assert!(response
        .headers()
        .get(SET_COOKIE)
        .unwrap()
        .to_str()
        .unwrap()
        .contains("HttpOnly"));
    assert!(response.text().unwrap().contains(">2</strong>"));
    assert!(server.get("/users/42").text().unwrap().contains("User 42"));
    assert_eq!(server.get("/users/nope").status(), 404);
    let api: Value = server.get("/api/time?source=smoke").json().unwrap();
    assert_eq!(api["query"]["source"], "smoke");
    let css = server.get("/css/site.css");
    assert_eq!(css.status(), 200);
    assert!(css.text().unwrap().contains("body"));

    let response = server.post_form(
        "/guestbook",
        &[
            ("name", "<b>Ada</b>"),
            ("message", "<script>hello</script>"),
        ],
        None,
    );
    assert_eq!(response.status(), 303);
    assert_eq!(response.headers().get(LOCATION).unwrap(), "/guestbook");
    let body = server.get("/guestbook").text().unwrap();
    assert!(body.contains("&lt;b&gt;Ada&lt;/b&gt;"));
    assert!(body.contains("&lt;script&gt;hello&lt;/script&gt;"));
    assert!(!body.contains("<script>hello</script>"));
}

fn forum_app() {
    let server = start_server("rust_forum", "forum", false);
    let response = server.post_form(
        "/register",
        &[
            ("username", "forum_user"),
            ("password", "correct horse battery"),
        ],
        None,
    );
    assert!(response.status().is_redirection());
    let auth_cookie = cookie(&response);

    let response = server.post_form(
        "/b/general",
        &[
            ("title", "<b>Ported forum</b>"),
            ("body", "Hello community"),
        ],
        Some(&auth_cookie),
    );
    assert!(response.status().is_redirection());
    let post_path = response
        .headers()
        .get(LOCATION)
        .unwrap()
        .to_str()
        .unwrap()
        .to_string();
    let response = server.post_form(
        &post_path,
        &[("body", "<script>comment</script>")],
        Some(&auth_cookie),
    );
    assert!(response.status().is_redirection());
    let body = server.get(&post_path).text().unwrap();
    assert!(body.contains("&lt;b&gt;Ported forum&lt;/b&gt;"));
    assert!(body.contains("&lt;script&gt;comment&lt;/script&gt;"));
    assert!(!body.contains("<script>comment</script>"));

    let post_id = post_path.rsplit('/').next().unwrap();
    let response = server.get(&format!("/events/{post_id}"));
    assert_eq!(response.status(), 200);
    assert!(response
        .headers()
        .get("content-type")
        .unwrap()
        .to_str()
        .unwrap()
        .starts_with("text/event-stream"));
    let mut stream = BufReader::new(response);
    let mut event = String::new();
    for _ in 0..20 {
        let mut line = String::new();
        stream.read_line(&mut line).unwrap();
        event.push_str(&line);
        if event.contains("event: post:") && event.contains("data:") {
            break;
        }
    }
    assert!(event.contains("event: post:"));
    assert!(event.contains("comment"));

    let response = server.post_form(
        "/vote",
        &[
            ("kind", "post"),
            ("id", post_id),
            ("direction", "up"),
            ("next", &post_path),
        ],
        Some(&auth_cookie),
    );
    assert!(response.status().is_redirection());
    assert!(server
        .get("/u/forum_user")
        .text()
        .unwrap()
        .contains("forum_user"));
    let metrics: Value = server.get("/metrics").json().unwrap();
    assert!(metrics["requests_total"].as_u64().unwrap() >= 7);
}

fn video_app() {
    let server = start_server("rust_video", "video", true);
    let response = server.post_form(
        "/register",
        &[
            ("username", "video_user"),
            ("password", "correct horse battery"),
        ],
        None,
    );
    assert!(response.status().is_redirection());
    let cookie_value = response
        .headers()
        .get(SET_COOKIE)
        .unwrap()
        .to_str()
        .unwrap();
    assert!(cookie_value.contains("Secure"));
    let auth_cookie = cookie(&response);

    let content = b"streamable-video-content".repeat(100_000);
    let form = multipart::Form::new().text("title", "Smoke clip").part(
        "video",
        multipart::Part::bytes(content.clone())
            .file_name("clip.mp4")
            .mime_str("video/mp4")
            .unwrap(),
    );
    let response = server
        .client
        .post(server.url("/upload"))
        .header(COOKIE, &auth_cookie)
        .multipart(form)
        .send()
        .unwrap();
    assert!(response.status().is_redirection());
    let watch_path = response
        .headers()
        .get(LOCATION)
        .unwrap()
        .to_str()
        .unwrap()
        .to_string();
    let video_id = watch_path.rsplit('/').next().unwrap();

    let mut rejected = format!("ws://127.0.0.1:{}/chat/{video_id}", server.port)
        .into_client_request()
        .unwrap();
    rejected
        .headers_mut()
        .insert(COOKIE, WsHeaderValue::from_str(&auth_cookie).unwrap());
    rejected.headers_mut().insert(
        ORIGIN,
        WsHeaderValue::from_static("http://attacker.invalid"),
    );
    assert!(tungstenite::connect(rejected).is_err());

    let mut request = format!("ws://127.0.0.1:{}/chat/{video_id}", server.port)
        .into_client_request()
        .unwrap();
    request
        .headers_mut()
        .insert(COOKIE, WsHeaderValue::from_str(&auth_cookie).unwrap());
    let (mut socket, response) = tungstenite::connect(request).unwrap();
    assert_eq!(response.status(), 101);
    let welcome: Value =
        serde_json::from_str(&socket.read().unwrap().into_text().unwrap()).unwrap();
    assert!(welcome["text"]
        .as_str()
        .unwrap()
        .contains("welcome, you can chat"));
    socket
        .send(Message::Text("smoke chat message".into()))
        .unwrap();
    let message: Value =
        serde_json::from_str(&socket.read().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(message["user"], "video_user");
    assert_eq!(message["text"], "smoke chat message");
    socket.close(None).unwrap();

    assert_eq!(server.get(&watch_path).status(), 200);
    let response = server
        .client
        .get(server.url(&format!("/video/{video_id}")))
        .header("Range", "bytes=2-6")
        .send()
        .unwrap();
    assert_eq!(response.status(), 206);
    assert_eq!(
        response.headers().get("content-range").unwrap(),
        &format!("bytes 2-6/{}", content.len())
    );
    assert_eq!(response.bytes().unwrap().as_ref(), &content[2..7]);
    let response = server.get(&format!("/video/{video_id}"));
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers().get("accept-ranges").unwrap(), "bytes");
    assert_eq!(response.bytes().unwrap().as_ref(), content.as_slice());
    assert!(server.get(&watch_path).text().unwrap().contains("1 views"));
    let metrics: Value = server.get("/metrics").json().unwrap();
    assert!(metrics["requests_total"].as_u64().unwrap() >= 6);
}

#[test]
fn rust_cli_and_application_smoke_suite() {
    run_smoke_suite();
}
