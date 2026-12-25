use std::{
    env, fs,
    io::{self, BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{Arc, Barrier},
    thread,
    time::{Duration, Instant},
};

struct Options {
    binary: Option<PathBuf>,
    seconds: f64,
    warmup: f64,
    concurrency: usize,
    json: Option<PathBuf>,
}

struct WorkerResult {
    latencies_ms: Vec<f64>,
    errors: u64,
    warmup_requests: u64,
}

struct RunningServer(Child);

impl Drop for RunningServer {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn parse_options() -> Result<Options, String> {
    let mut options = Options {
        binary: None,
        seconds: 5.0,
        warmup: 1.0,
        concurrency: 8,
        json: None,
    };
    let mut args = env::args().skip(1);
    while let Some(argument) = args.next() {
        let value = |args: &mut std::iter::Skip<env::Args>, name: &str| {
            args.next().ok_or_else(|| format!("{name} needs a value"))
        };
        match argument.as_str() {
            "--binary" => options.binary = Some(PathBuf::from(value(&mut args, "--binary")?)),
            "--seconds" => {
                options.seconds = value(&mut args, "--seconds")?
                    .parse()
                    .map_err(|_| "--seconds must be a positive number".to_string())?
            }
            "--warmup" => {
                options.warmup = value(&mut args, "--warmup")?
                    .parse()
                    .map_err(|_| "--warmup must be a non-negative number".to_string())?
            }
            "--concurrency" => {
                options.concurrency = value(&mut args, "--concurrency")?
                    .parse()
                    .map_err(|_| "--concurrency must be a positive integer".to_string())?
            }
            "--json" => options.json = Some(PathBuf::from(value(&mut args, "--json")?)),
            "--help" | "-h" => {
                println!(
                    "Usage: cargo run --release --bin nyx-benchmark -- [--binary PATH] \
                     [--seconds N] [--warmup N] [--concurrency N] [--json PATH]"
                );
                std::process::exit(0);
            }
            unknown => return Err(format!("unknown option: {unknown}")),
        }
    }
    if !options.seconds.is_finite()
        || options.seconds <= 0.0
        || options.seconds > 600.0
        || !options.warmup.is_finite()
        || options.warmup < 0.0
        || options.warmup > 600.0
        || options.concurrency == 0
        || options.concurrency > 256
    {
        return Err(
            "--seconds must be in (0, 600], --warmup in [0, 600], and --concurrency in [1, 256]"
                .to_string(),
        );
    }
    Ok(options)
}

fn workspace_root() -> &'static Path {
    Path::new(env!("CARGO_MANIFEST_DIR"))
}

fn executable(path: PathBuf) -> PathBuf {
    #[cfg(windows)]
    {
        path.with_extension("exe")
    }
    #[cfg(not(windows))]
    {
        path
    }
}

fn free_port() -> io::Result<u16> {
    let listener = TcpListener::bind(("127.0.0.1", 0))?;
    Ok(listener.local_addr()?.port())
}

fn standalone_binary(
    options: &Options,
) -> Result<(PathBuf, Option<PathBuf>), Box<dyn std::error::Error>> {
    if let Some(binary) = &options.binary {
        if !binary.is_file() {
            return Err(format!("Rust app executable not found: {}", binary.display()).into());
        }
        return Ok((binary.canonicalize()?, None));
    }

    let root = workspace_root();
    let cli = executable(root.join("target").join("release").join("nyx"));
    if !cli.is_file() {
        return Err("Nyx CLI is missing; run `cargo build --release --bin nyx` first".into());
    }
    let folder = env::temp_dir().join(format!("nyx-rust-bench-{}", uuid::Uuid::new_v4()));
    fs::create_dir_all(&folder)?;
    let binary = executable(folder.join("bench"));
    let build = Command::new(cli)
        .arg("build")
        .arg(root.join("examples").join("rust_native"))
        .arg("--output")
        .arg(&binary)
        .current_dir(root)
        .output()?;
    if !build.status.success() {
        let _ = fs::remove_dir_all(&folder);
        return Err(format!(
            "standalone app build failed:\n{}{}",
            String::from_utf8_lossy(&build.stdout),
            String::from_utf8_lossy(&build.stderr)
        )
        .into());
    }
    Ok((binary, Some(folder)))
}

fn connect(port: u16) -> io::Result<BufReader<TcpStream>> {
    let stream = TcpStream::connect_timeout(
        &std::net::SocketAddr::from(([127, 0, 0, 1], port)),
        Duration::from_secs(2),
    )?;
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    stream.set_write_timeout(Some(Duration::from_secs(5)))?;
    Ok(BufReader::new(stream))
}

fn request(connection: &mut BufReader<TcpStream>) -> io::Result<bool> {
    connection
        .get_mut()
        .write_all(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")?;
    let mut status_line = String::new();
    connection.read_line(&mut status_line)?;
    let ok = status_line.split_whitespace().nth(1) == Some("200");
    let mut content_length = 0usize;
    loop {
        let mut line = String::new();
        connection.read_line(&mut line)?;
        if line == "\r\n" || line.is_empty() {
            break;
        }
        if let Some((name, value)) = line.split_once(':') {
            if name.eq_ignore_ascii_case("content-length") {
                content_length = value
                    .trim()
                    .parse()
                    .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
            }
        }
    }
    let mut body = vec![0; content_length];
    connection.read_exact(&mut body)?;
    Ok(ok && !body.is_empty())
}

fn worker(port: u16, barrier: Arc<Barrier>, warmup: Duration, duration: Duration) -> WorkerResult {
    let mut result = WorkerResult {
        latencies_ms: Vec::new(),
        errors: 0,
        warmup_requests: 0,
    };
    barrier.wait();
    let started = Instant::now();
    let warmup_ends = started + warmup;
    let stop_at = warmup_ends + duration;
    let mut connection = None;
    while Instant::now() < stop_at {
        if connection.is_none() {
            match connect(port) {
                Ok(stream) => connection = Some(stream),
                Err(_) => {
                    result.errors += 1;
                    thread::sleep(Duration::from_millis(5));
                    continue;
                }
            }
        }
        let started = Instant::now();
        match request(connection.as_mut().expect("connected above")) {
            Ok(true) => {
                let elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
                if started < warmup_ends {
                    result.warmup_requests += 1;
                } else {
                    result.latencies_ms.push(elapsed_ms);
                }
            }
            _ => {
                result.errors += 1;
                connection = None;
            }
        }
    }
    result
}

fn percentile(samples: &[f64], share: f64) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    let index = ((samples.len() - 1) as f64 * share).floor() as usize;
    samples[index]
}

fn run(options: Options) -> Result<(), Box<dyn std::error::Error>> {
    let (binary, temp_folder) = standalone_binary(&options)?;
    let port = free_port()?;
    let mut child = RunningServer(
        Command::new(&binary)
            .current_dir(temp_folder.as_deref().unwrap_or(workspace_root()))
            .env("NYX_HOST", "127.0.0.1")
            .env("NYX_PORT", port.to_string())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()?,
    );

    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if let Some(status) = child.0.try_wait()? {
            let mut error = String::new();
            if let Some(mut stderr) = child.0.stderr.take() {
                let _ = stderr.read_to_string(&mut error);
            }
            return Err(format!("Rust server exited ({status}): {error}").into());
        }
        if TcpStream::connect(("127.0.0.1", port)).is_ok() {
            break;
        }
        if Instant::now() >= deadline {
            return Err("Rust server did not start within 10 seconds".into());
        }
        thread::sleep(Duration::from_millis(25));
    }

    let barrier = Arc::new(Barrier::new(options.concurrency + 1));
    let workers = (0..options.concurrency)
        .map(|_| {
            let barrier = Arc::clone(&barrier);
            let warmup = Duration::from_secs_f64(options.warmup);
            let duration = Duration::from_secs_f64(options.seconds);
            thread::spawn(move || worker(port, barrier, warmup, duration))
        })
        .collect::<Vec<_>>();
    let started = Instant::now();
    barrier.wait();
    let results = workers
        .into_iter()
        .map(|worker| worker.join().map_err(|_| "benchmark worker panicked"))
        .collect::<Result<Vec<_>, _>>()?;
    let elapsed = (started.elapsed().as_secs_f64() - options.warmup).max(0.001);
    let errors = results.iter().map(|result| result.errors).sum::<u64>();
    let warmup_requests = results
        .iter()
        .map(|result| result.warmup_requests)
        .sum::<u64>();
    let mut latencies_ms = results
        .into_iter()
        .flat_map(|result| result.latencies_ms)
        .collect::<Vec<_>>();
    latencies_ms.sort_by(f64::total_cmp);
    let median = if latencies_ms.is_empty() {
        0.0
    } else if latencies_ms.len() % 2 == 0 {
        (latencies_ms[latencies_ms.len() / 2 - 1] + latencies_ms[latencies_ms.len() / 2]) / 2.0
    } else {
        percentile(&latencies_ms, 0.5)
    };
    let requests = latencies_ms.len();
    let report = serde_json::json!({
        "binary": binary.display().to_string(),
        "duration_seconds": elapsed,
        "concurrency": options.concurrency,
        "requests": requests,
        "warmup_requests": warmup_requests,
        "errors": errors,
        "requests_per_second": requests as f64 / elapsed,
        "latency_ms": {
            "median": median,
            "p95": percentile(&latencies_ms, 0.95),
            "p99": percentile(&latencies_ms, 0.99),
        }
    });
    println!(
        "{:.2} req/s; {requests} requests; {errors} errors; latency median {:.3} ms, p95 {:.3} ms, p99 {:.3} ms",
        requests as f64 / elapsed,
        median,
        percentile(&latencies_ms, 0.95),
        percentile(&latencies_ms, 0.99)
    );
    if let Some(path) = options.json {
        fs::write(path, serde_json::to_vec_pretty(&report)?)?;
    }
    drop(child);
    if let Some(folder) = temp_folder {
        fs::remove_dir_all(folder)?;
    }
    if errors > 0 {
        return Err(format!("benchmark observed {errors} failed requests").into());
    }
    Ok(())
}

fn main() {
    match parse_options().and_then(|options| run(options).map_err(|error| error.to_string())) {
        Ok(()) => {}
        Err(error) => {
            eprintln!("{error}");
            std::process::exit(2);
        }
    }
}
