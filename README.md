<div align="center">

# Nyx

### Write Rust. Ship a standalone web app.

Nyx is a Rust web framework and CLI for building, testing, and compiling web applications into native executables.

[![Rust CI](https://github.com/baeumann/nyx/actions/workflows/rust.yml/badge.svg)](https://github.com/baeumann/nyx/actions/workflows/rust.yml)
![Rust stable](https://img.shields.io/badge/Rust-stable-orange?logo=rust)
![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-5965e0)

[Quick start](#quick-start) · [Features](#features) · [Examples](#examples) · [Build and deploy](#build-and-deploy-an-app) · [Compatibility](#compatibility)

</div>

---

## Quick start

Install the stable Rust toolchain, clone the repository, then install Nyx:

```console
git clone https://github.com/baeumann/nyx.git
cd nyx
cargo install --path . --locked --bin nyx
nyx --init hello-nyx
nyx run hello-nyx
```

The generated project is a regular Rust Cargo app. You can also add routes directly:

```rust
use nyx::{routing::get, App};

fn main() -> std::io::Result<()> {
    App::new()
        .route("/", get(|| async { "Hello from Nyx!" }))
        .with_metrics()
        .run()
}
```

## Build and deploy an app

`nyx build` runs Cargo's optimized release build and copies the app executable to the path you choose. By default it
builds for the host OS and architecture. Pass `--target <triple>` to ask Cargo to build for another Rust target; the
target triple is also used to locate the resulting executable and choose its platform extension.

On Linux or macOS:

```console
nyx build hello-nyx --output dist/hello-nyx
```

On Windows PowerShell:

```powershell
nyx build .\hello-nyx --output .\dist\hello-nyx.exe
```

For example, to cross-compile for 64-bit Linux from another host:

```console
rustup target add x86_64-unknown-linux-gnu
nyx build hello-nyx --target x86_64-unknown-linux-gnu --output dist/hello-nyx
```

Install the matching Rust target first. Cross-OS targets may also require a compatible linker or platform SDK; for
reliable Windows and macOS binaries, build on a matching runner. The output includes the Rust app and Nyx code, so the
deployed host doesn't need the Nyx CLI, Cargo, or the app's source tree. It is not a universal binary: the target host
must have a compatible OS, CPU architecture, and system libraries. For Linux, build on the deployment distro or
container base when you need compatibility with an older glibc.

### Run it in production

Copy the executable to the server and run it under that host's service manager or container runtime. `nyx build` copies
only the executable: also provide any external files your app reads and a writable, persistent working directory for
SQLite files or uploads. The video example stores media under `VIDEO_DATA` (default `./video-data`).

For a Linux/macOS server behind a local TLS-terminating reverse proxy:

```sh
NYX_HOST=127.0.0.1 NYX_PORT=8080 NYX_COOKIE_SECURE=true ./hello-nyx
```

On Windows PowerShell:

```powershell
$env:NYX_HOST = "127.0.0.1"
$env:NYX_PORT = "8080"
$env:NYX_COOKIE_SECURE = "true"
.\hello-nyx.exe
```

Set `NYX_SESSION_SECRET` to a securely generated value of at least 32 bytes for apps using sessions; keep it in your
host's secret manager, not in source control. Configure `DATABASE_URL` for PostgreSQL, or ensure the app's SQLite
database is on persistent storage. For direct TLS, set both `NYX_TLS_CERT` and `NYX_TLS_KEY`; otherwise terminate TLS
at a reverse proxy and keep the app listener private. Use `NYX_HOST=0.0.0.0` only when clients should connect to the
app process directly.

There is no cloud deployment command: upload the app executable and its required data/configuration to your hosting
provider. The CI matrix builds the `rust_native` example for Linux, macOS, and Windows and exposes the Windows executable
and Unix tar archives as short-lived Actions artifacts. The Unix archives preserve executable permissions. Pushing a
`v*` tag matching the Cargo package version publishes **Nyx CLI** release archives, not your app; adapt the workflow's
app-build step to build your own project.

## Features

| Area | Included |
| --- | --- |
| **Web** | Axum routing, nested routers, static files, gzip, TLS |
| **Data** | SQLite and PostgreSQL adapters, managed schemas, bound queries |
| **App services** | Password-hashed accounts, signed sessions, cache, rate limits, job queue, events |
| **Uploads** | Bounded streaming multipart handling |
| **Operations** | Health checks, route and request metrics, Prometheus output, process and OS telemetry |
| **Deployment** | Release-mode builds that produce standalone application executables |

Cross-site state-changing requests are blocked by default. `App::with_cross_origin()` opts an app out when cross-origin
writes are intentional. Configure `NYX_TLS_CERT` and `NYX_TLS_KEY` together to enable TLS; Nyx sets secure session
cookies automatically when serving TLS.

### Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `NYX_HOST` | Listener host | `127.0.0.1` |
| `NYX_PORT` | Listener port | `8000` |
| `NYX_TLS_CERT`, `NYX_TLS_KEY` | TLS certificate and private key (set both) | unset |
| `NYX_SESSION_SECRET` | Session signing key; at least 32 bytes | required by session-based examples |
| `NYX_COOKIE_SECURE` | Set `Secure` on cookies behind a TLS-terminating proxy | `false` |
| `DATABASE_URL` | Optional PostgreSQL connection URL | SQLite |
| `VIDEO_DATA` | Video file storage directory | `./video-data` |

## Examples

| Project | Demonstrates |
| --- | --- |
| [`rust_native`](https://github.com/baeumann/nyx/tree/main/examples/rust_native) | Native handlers, gzip, metrics, and bounded uploads |
| [`rust_site`](https://github.com/baeumann/nyx/tree/main/examples/rust_site) | Route parameters, JSON, static CSS, signed sessions, and guestbook |
| [`rust_forum`](https://github.com/baeumann/nyx/tree/main/examples/rust_forum) | Accounts, posts, comments, voting, rate limiting, and cache |
| [`rust_video`](https://github.com/baeumann/nyx/tree/main/examples/rust_video) | Uploads, range playback, accounts, and WebSocket chat |
| [`rust_metrics`](https://github.com/baeumann/nyx/tree/main/examples/rust_metrics) | Health, database metrics, Prometheus, and demo traffic |

The metrics endpoint serves JSON at `/metrics`, Prometheus text at `/metrics?format=prometheus`, and shared-database
request/error totals at `/metrics?show=cluster`. `/health` reports `ok`, `degraded`, or `failing`; an unreachable
configured database produces HTTP 503.

## Database

Managed schemas add declared columns without dropping existing data. Table operations validate identifiers and bind
values:

```rust
use nyx::database::{ColumnDefinition, ColumnType, Database, TableDefinition, Value};

let database = Database::connect(None, "app.db", false).await?;
database
    .ensure_schema(&[TableDefinition::new("notes").column(
        ColumnDefinition::new("title", ColumnType::ShortText { max_length: 120 }).required(),
    )])
    .await?;
let notes = database.table("notes")?;
let id = notes.add(&[("title", Value::Text("first note".into()))]).await?;
let saved_note = notes.get(id).await?;
```

Handlers can access session state through `Extension<nyx::session::SessionContext>`. Session cookies are `HttpOnly`
and `SameSite=Lax`.

## Build, test, and benchmark

```console
cargo build --release --locked
cargo test --locked
cargo fmt --all -- --check
cargo clippy --locked --all-targets --all-features -- -D warnings
cargo run --release --locked --bin nyx-benchmark -- --seconds 5 --warmup 1 --concurrency 8
```

`cargo test` includes the end-to-end smoke suite, which builds and exercises the CLI and all example apps. The
benchmark drives the standalone native example over loopback HTTP and reports throughput and latency percentiles;
results describe that machine and workload, not a general production capacity guarantee.

## Compatibility

> [!IMPORTANT]
> This is a Rust framework, not a source-compatible replacement for the former `.nyx` / `.pyp` application runtime.
> Those formats are no longer supported. Rewrite apps as Rust Cargo projects before building; there is no automatic
> syntax or legacy database migration.

Some former dashboard counters—including connection and stream totals, cache hit ratios, and complete cluster health
aggregation—do not have Rust equivalents yet. PostgreSQL behavior should be validated against a live server before
production deployment. Back up legacy database data and migrate it explicitly.
