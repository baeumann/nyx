use nyx::{
    axum::{
        extract::{Multipart, Path},
        http::StatusCode,
        response::Html,
    },
    routing::{get, post},
    upload::{self, UploadError},
    App,
};

async fn upload_file(mut multipart: Multipart) -> Result<String, StatusCode> {
    while let Some(field) = multipart
        .next_field()
        .await
        .map_err(|_| StatusCode::BAD_REQUEST)?
    {
        if field.name() == Some("file") {
            let stored = upload::store_field(field, "uploads", 1_000_000)
                .await
                .map_err(|error| match error {
                    UploadError::TooLarge { .. } => StatusCode::PAYLOAD_TOO_LARGE,
                    UploadError::InvalidFilename
                    | UploadError::EmptyFile
                    | UploadError::InvalidLimit
                    | UploadError::Multipart(_) => StatusCode::BAD_REQUEST,
                    UploadError::Cleanup(_) | UploadError::Io(_) => {
                        StatusCode::INTERNAL_SERVER_ERROR
                    }
                })?;
            return Ok(format!("{}|{}", stored.safe_name, stored.size));
        }
    }
    Err(StatusCode::BAD_REQUEST)
}

fn main() -> std::io::Result<()> {
    let app = App::new()
        .route("/", get(|| async { "Nyx native Rust app" }))
        .route(
            "/hello/{name}",
            get(|Path(name): Path<String>| async move {
                Html(format!("<h1>Hello, {}!</h1>", nyx::escape_html(&name)))
            }),
        )
        .route("/upload", post(upload_file))
        .route("/large", get(|| async { "compression test ".repeat(128) }))
        .with_compression()
        .with_metrics();

    app.run()
}
