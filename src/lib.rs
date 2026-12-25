use std::{
    io,
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    path::Path,
};

pub use axum;
pub use axum::{body::Body, routing, Router};
use axum::{
    http::{Request, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
};
use axum_server::tls_rustls::RustlsConfig;
use tower_http::{compression::CompressionLayer, services::ServeDir};
pub mod accounts;
pub mod cache;
pub mod database;
pub mod events;
pub mod jobs;
pub mod metrics;
pub mod session;
pub mod upload;
pub use tokio;

#[derive(Clone, Default)]
pub struct App {
    router: Router,
    cross_origin: bool,
}

impl App {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn from_router(router: Router) -> Self {
        Self {
            router,
            cross_origin: false,
        }
    }

    pub fn route(mut self, path: &str, methods: axum::routing::MethodRouter) -> Self {
        self.router = self.router.route(path, methods);
        self
    }

    pub fn nest(mut self, path: &str, router: Router) -> Self {
        self.router = self.router.nest(path, router);
        self
    }

    pub fn serve_dir(mut self, path: &str, directory: impl AsRef<Path>) -> Self {
        self.router = self
            .router
            .nest_service(path, ServeDir::new(directory.as_ref()));
        self
    }

    pub fn with_compression(mut self) -> Self {
        self.router = self.router.layer(CompressionLayer::new());
        self
    }

    pub fn with_metrics(mut self) -> Self {
        self.router = metrics::layer(self.router);
        self
    }

    pub fn with_metrics_and_database(mut self, database: database::Database) -> Self {
        self.router = metrics::layer_with_database(self.router, database);
        self
    }

    pub fn with_session_store(mut self, store: session::SessionStore) -> Self {
        self.router = session::layer(self.router, store);
        self
    }

    pub fn with_cross_origin(mut self) -> Self {
        self.cross_origin = true;
        self
    }

    pub fn router(self) -> Router {
        if self.cross_origin {
            self.router
        } else {
            self.router
                .layer(middleware::from_fn(reject_cross_site_requests))
        }
    }

    pub async fn serve(self, address: impl tokio::net::ToSocketAddrs) -> io::Result<()> {
        let listener = tokio::net::TcpListener::bind(address).await?;
        self.serve_listener(listener).await
    }

    async fn serve_listener(self, listener: tokio::net::TcpListener) -> io::Result<()> {
        report_listening_address("http", listener.local_addr()?);
        axum::serve(listener, self.router())
            .await
            .map_err(io::Error::other)
    }

    pub async fn serve_tls(
        self,
        address: SocketAddr,
        certificate: impl AsRef<Path>,
        private_key: impl AsRef<Path>,
    ) -> io::Result<()> {
        let config = RustlsConfig::from_pem_file(certificate, private_key).await?;
        report_listening_address("https", address);
        axum_server::bind_rustls(address, config)
            .serve(self.router().into_make_service())
            .await
            .map_err(io::Error::other)
    }

    pub fn run(self) -> io::Result<()> {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()?;
        runtime.block_on(self.run_async())
    }

    pub async fn run_async(self) -> io::Result<()> {
        let host = std::env::var("NYX_HOST").unwrap_or_else(|_| "127.0.0.1".to_string());
        let port_is_explicit = std::env::var_os("NYX_PORT").is_some();
        let port = std::env::var("NYX_PORT")
            .unwrap_or_else(|_| "8000".to_string())
            .parse::<u16>()
            .map_err(|error| io::Error::new(io::ErrorKind::InvalidInput, error))?;
        match (
            std::env::var_os("NYX_TLS_CERT"),
            std::env::var_os("NYX_TLS_KEY"),
        ) {
            (Some(certificate), Some(private_key)) => {
                let address = tokio::net::lookup_host((host.as_str(), port))
                    .await?
                    .next()
                    .ok_or_else(|| {
                        io::Error::new(
                            io::ErrorKind::AddrNotAvailable,
                            "host resolved to no addresses",
                        )
                    })?;
                self.serve_tls(address, certificate, private_key).await
            }
            (None, None) => {
                let listener =
                    bind_listener(&host, port, cfg!(debug_assertions) && !port_is_explicit).await?;
                self.serve_listener(listener).await
            }
            _ => Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "NYX_TLS_CERT and NYX_TLS_KEY must be configured together",
            )),
        }
    }
}

async fn bind_listener(
    host: &str,
    port: u16,
    allow_development_fallback: bool,
) -> io::Result<tokio::net::TcpListener> {
    match tokio::net::TcpListener::bind((host, port)).await {
        Ok(listener) => Ok(listener),
        Err(error) if allow_development_fallback && error.kind() == io::ErrorKind::AddrInUse => {
            eprintln!("Port {port} is already in use; selecting an available development port.");
            tokio::net::TcpListener::bind((host, 0)).await
        }
        Err(error) => Err(error),
    }
}

fn browser_url(scheme: &str, address: SocketAddr) -> String {
    let ip = match address.ip() {
        IpAddr::V4(ip) if ip.is_unspecified() => IpAddr::V4(Ipv4Addr::LOCALHOST),
        IpAddr::V6(ip) if ip.is_unspecified() => IpAddr::V6(Ipv6Addr::LOCALHOST),
        ip => ip,
    };
    format!("{scheme}://{}", SocketAddr::new(ip, address.port()))
}

fn report_listening_address(scheme: &str, address: SocketAddr) {
    if address.ip().is_unspecified() {
        println!("Nyx listening on {address}");
    }
    println!("Open in browser: {}", browser_url(scheme, address));
}

async fn reject_cross_site_requests(request: Request<Body>, next: Next) -> Response {
    let unsafe_method = matches!(
        request.method().as_str(),
        "POST" | "PUT" | "PATCH" | "DELETE"
    );
    if unsafe_method && is_cross_site(&request) {
        return (StatusCode::FORBIDDEN, "Cross-site request blocked").into_response();
    }
    next.run(request).await
}

fn is_cross_site(request: &Request<Body>) -> bool {
    if let Some(fetch_site) = request.headers().get("sec-fetch-site") {
        return fetch_site
            .to_str()
            .map(|site| !matches!(site, "same-origin" | "none"))
            .unwrap_or(true);
    }
    let Some(origin) = request.headers().get("origin") else {
        return false;
    };
    let Ok(origin) = origin.to_str() else {
        return true;
    };
    let Some(origin_authority) = origin
        .split_once("://")
        .map(|(_, rest)| rest.split(['/', '?', '#']).next().unwrap_or_default())
    else {
        return true;
    };
    let Some(host) = request.headers().get("host") else {
        return true;
    };
    host.to_str()
        .map(|host| !origin_authority.eq_ignore_ascii_case(host))
        .unwrap_or(true)
}

pub fn escape_html(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#x27;")
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        body::to_bytes,
        http::{Method, Request},
        routing::post,
    };
    use tower::ServiceExt;

    #[test]
    fn escapes_html_text() {
        assert_eq!(
            escape_html("<script>&\"'"),
            "&lt;script&gt;&amp;&quot;&#x27;"
        );
    }

    #[test]
    fn constructs_a_router_with_routes() {
        let _app = App::new().route("/", routing::get(|| async { "ok" }));
    }

    #[test]
    fn browser_url_includes_the_bound_ip_and_port() {
        assert_eq!(
            browser_url("http", "127.0.0.1:8123".parse().unwrap()),
            "http://127.0.0.1:8123"
        );
        assert_eq!(
            browser_url("http", "0.0.0.0:8123".parse().unwrap()),
            "http://127.0.0.1:8123"
        );
        assert_eq!(
            browser_url("https", "[::1]:8123".parse().unwrap()),
            "https://[::1]:8123"
        );
    }

    #[tokio::test]
    async fn development_listener_falls_back_only_when_port_was_not_explicit() {
        let occupied = tokio::net::TcpListener::bind(("127.0.0.1", 0))
            .await
            .unwrap();
        let port = occupied.local_addr().unwrap().port();

        let fallback = bind_listener("127.0.0.1", port, true).await.unwrap();
        assert_ne!(fallback.local_addr().unwrap().port(), port);

        let error = bind_listener("127.0.0.1", port, false).await.err().unwrap();
        assert_eq!(error.kind(), io::ErrorKind::AddrInUse);
    }

    #[tokio::test]
    async fn blocks_cross_site_mutations_unless_explicitly_enabled() {
        let protected = App::new()
            .route("/update", post(|| async { "updated" }))
            .router();
        let request = || {
            Request::builder()
                .method(Method::POST)
                .uri("/update")
                .header("host", "nyx.example")
                .header("origin", "https://evil.example")
                .body(Body::empty())
                .unwrap()
        };
        let response = protected.clone().oneshot(request()).await.unwrap();
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        assert_eq!(
            to_bytes(response.into_body(), 1024).await.unwrap(),
            "Cross-site request blocked"
        );

        let allowed = App::new()
            .with_cross_origin()
            .route("/update", post(|| async { "updated" }))
            .router();
        assert_eq!(
            allowed.oneshot(request()).await.unwrap().status(),
            StatusCode::OK
        );
    }
}
