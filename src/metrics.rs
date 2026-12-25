use crate::database::{Database, Value};
use axum::{
    body::Body,
    extract::{MatchedPath, Query, State},
    http::{header, Request, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::get,
    Json, Router,
};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::{
    collections::{BTreeMap, VecDeque},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use sysinfo::{Disks, Pid, ProcessesToUpdate, System};

const LATENCY_BUCKETS_MS: [u64; 12] = [1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000];
const ROUTE_LIMIT: usize = 300;
const ROUTE_SNAPSHOT_LIMIT: usize = 20;
const HISTORY_SECONDS: usize = 300;
const HISTORY_SNAPSHOT_SECONDS: usize = 60;
const METHODS: [&str; 9] = [
    "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "CONNECT", "TRACE",
];

#[derive(Default, Serialize)]
pub struct MetricsSnapshot {
    pub requests_total: u64,
    pub errors_total: u64,
    pub uptime_seconds: u64,
    pub http: HttpSnapshot,
    pub status_codes: BTreeMap<u16, u64>,
    pub methods: BTreeMap<String, u64>,
    pub latency_ms: LatencySnapshot,
    pub routes: Vec<RouteSnapshot>,
    pub history: HistorySnapshot,
    pub event_loop: EventLoopSnapshot,
    pub system: SystemSnapshot,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cluster: Option<ClusterSnapshot>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub database: Option<crate::database::DatabaseMetricsSnapshot>,
}

#[derive(Default, Serialize)]
pub struct HttpSnapshot {
    pub requests_per_second: f64,
    pub requests_per_second_average: f64,
    pub in_flight: u64,
    pub errors_last_minute: u64,
    pub requests_last_minute: u64,
    pub status: BTreeMap<String, u64>,
}

#[derive(Clone, Default, Serialize)]
pub struct EventLoopSnapshot {
    pub delay_ms: f64,
    pub slowest_delay_ms_last_minute: f64,
}

struct InFlightGuard<'a>(&'a AtomicU64);

impl Drop for InFlightGuard<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::Relaxed);
    }
}

#[derive(Clone, Default, Serialize)]
pub struct SystemSnapshot {
    pub pid: u32,
    pub host: String,
    pub cpu_seconds: Option<f64>,
    pub cpu_percent: Option<f64>,
    pub memory_bytes: Option<u64>,
    pub load_average: Option<[f64; 3]>,
    pub open_files: Option<usize>,
    pub threads: Option<usize>,
    pub disk_free_bytes: Option<u64>,
    pub disk_free_percent: Option<f64>,
}

#[derive(Default, Serialize)]
pub struct LatencySnapshot {
    pub average: f64,
    pub p50: f64,
    pub p95: f64,
    pub p99: f64,
    pub slowest: f64,
}

#[derive(Serialize)]
pub struct RouteSnapshot {
    pub route: String,
    pub requests: u64,
    pub average_ms: f64,
    pub slowest_ms: f64,
    pub errors: u64,
}

#[derive(Default, Serialize)]
pub struct HistorySnapshot {
    pub seconds: usize,
    pub requests: Vec<u64>,
    pub errors: Vec<u64>,
    pub average_ms: Vec<f64>,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct ProcessMetrics {
    pub instance: String,
    pub host: String,
    pub pid: u32,
    pub requests_total: u64,
    pub errors_total: u64,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct ClusterSnapshot {
    pub processes: usize,
    pub requests_total: u64,
    pub errors_total: u64,
    pub per_process: Vec<ProcessMetrics>,
}

#[derive(Serialize)]
pub struct HealthSnapshot {
    pub status: &'static str,
    pub uptime_seconds: u64,
    pub reasons: Vec<String>,
}

pub struct Metrics {
    started: Instant,
    requests: AtomicU64,
    errors: AtomicU64,
    in_flight: AtomicU64,
    statuses: [AtomicU64; 600],
    methods: [AtomicU64; METHODS.len()],
    latency_buckets: [AtomicU64; LATENCY_BUCKETS_MS.len() + 1],
    latency_total_nanos: AtomicU64,
    latency_max_nanos: AtomicU64,
    telemetry_started: AtomicBool,
    telemetry: Mutex<TelemetryState>,
    state: Mutex<MetricsState>,
}

struct TelemetryState {
    event_loop_samples: VecDeque<(Instant, f64)>,
    system: SystemSnapshot,
}

#[derive(Clone)]
struct MetricsLayerState {
    metrics: Arc<Metrics>,
    database: Option<Database>,
    process: ProcessMetrics,
    publisher_started: Arc<AtomicBool>,
    schema_ready: Arc<tokio::sync::OnceCell<()>>,
}

impl MetricsLayerState {
    fn process_with(&self, snapshot: &MetricsSnapshot) -> ProcessMetrics {
        ProcessMetrics {
            requests_total: snapshot.requests_total,
            errors_total: snapshot.errors_total,
            ..self.process.clone()
        }
    }
}

struct MetricsState {
    routes: HashMap<String, RouteMetrics>,
    history: Vec<HistoryBucket>,
}

#[derive(Clone, Copy, Default)]
struct HistoryBucket {
    second: Option<u64>,
    requests: u64,
    errors: u64,
    latency_total_nanos: u64,
}

#[derive(Default)]
struct RouteMetrics {
    requests: AtomicU64,
    errors: AtomicU64,
    latency_total_nanos: AtomicU64,
    latency_max_nanos: AtomicU64,
}

impl RouteMetrics {
    fn record(&self, status: StatusCode, elapsed: Duration) {
        self.requests.fetch_add(1, Ordering::Relaxed);
        if status.is_server_error() {
            self.errors.fetch_add(1, Ordering::Relaxed);
        }
        let nanos = duration_nanos(elapsed);
        self.latency_total_nanos.fetch_add(nanos, Ordering::Relaxed);
        self.latency_max_nanos.fetch_max(nanos, Ordering::Relaxed);
    }

    fn snapshot(&self, route: String) -> RouteSnapshot {
        let requests = self.requests.load(Ordering::Relaxed);
        let latency_total_nanos = self.latency_total_nanos.load(Ordering::Relaxed);
        RouteSnapshot {
            route,
            requests,
            average_ms: if requests == 0 {
                0.0
            } else {
                latency_total_nanos as f64 / requests as f64 / 1_000_000.0
            },
            slowest_ms: self.latency_max_nanos.load(Ordering::Relaxed) as f64 / 1_000_000.0,
            errors: self.errors.load(Ordering::Relaxed),
        }
    }
}

impl Metrics {
    pub fn new() -> Self {
        Self {
            started: Instant::now(),
            requests: AtomicU64::new(0),
            errors: AtomicU64::new(0),
            in_flight: AtomicU64::new(0),
            statuses: std::array::from_fn(|_| AtomicU64::new(0)),
            methods: std::array::from_fn(|_| AtomicU64::new(0)),
            latency_buckets: std::array::from_fn(|_| AtomicU64::new(0)),
            latency_total_nanos: AtomicU64::new(0),
            latency_max_nanos: AtomicU64::new(0),
            telemetry_started: AtomicBool::new(false),
            state: Mutex::new(MetricsState {
                routes: HashMap::new(),
                history: vec![HistoryBucket::default(); HISTORY_SECONDS],
            }),
            telemetry: Mutex::new(TelemetryState {
                event_loop_samples: VecDeque::new(),
                system: SystemSnapshot {
                    pid: std::process::id(),
                    host: system_host(),
                    ..SystemSnapshot::default()
                },
            }),
        }
    }

    pub fn snapshot(&self) -> MetricsSnapshot {
        let status_codes: BTreeMap<u16, u64> = self
            .statuses
            .iter()
            .enumerate()
            .filter_map(|(code, count)| {
                let count = count.load(Ordering::Relaxed);
                (code > 0 && count > 0).then_some((code as u16, count))
            })
            .collect();
        let methods = METHODS
            .iter()
            .zip(self.methods.iter())
            .filter_map(|(method, count)| {
                let count = count.load(Ordering::Relaxed);
                (count > 0).then(|| (method.to_string(), count))
            })
            .collect();
        let histogram = self
            .latency_buckets
            .iter()
            .map(|count| count.load(Ordering::Relaxed))
            .collect::<Vec<_>>();
        let requests = self.requests.load(Ordering::Relaxed);
        let latency_total_nanos = self.latency_total_nanos.load(Ordering::Relaxed);
        let latency_ms = LatencySnapshot {
            average: if requests == 0 {
                0.0
            } else {
                latency_total_nanos as f64 / requests as f64 / 1_000_000.0
            },
            p50: percentile_ms(&histogram, 0.50),
            p95: percentile_ms(&histogram, 0.95),
            p99: percentile_ms(&histogram, 0.99),
            slowest: self.latency_max_nanos.load(Ordering::Relaxed) as f64 / 1_000_000.0,
        };
        let state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut routes = state
            .routes
            .iter()
            .map(|(route, metrics)| metrics.snapshot(route.clone()))
            .collect::<Vec<_>>();
        routes.sort_by_key(|route| std::cmp::Reverse(route.requests));
        routes.truncate(ROUTE_SNAPSHOT_LIMIT);
        let history = history_snapshot(&state.history, unix_seconds(), HISTORY_SNAPSHOT_SECONDS);
        let requests_last_minute = history.requests.iter().sum::<u64>();
        let errors_last_minute = history.errors.iter().sum::<u64>();
        let uptime = self.started.elapsed();
        let mut status_classes = BTreeMap::new();
        for class in 1..=5 {
            let total = status_codes
                .iter()
                .filter(|(status, _)| **status / 100 == class)
                .map(|(_, count)| *count)
                .sum();
            status_classes.insert(format!("{class}xx"), total);
        }
        let rps_window = history.requests.iter().rev().take(10).sum::<u64>();
        let telemetry = self
            .telemetry
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let event_loop = EventLoopSnapshot {
            delay_ms: telemetry
                .event_loop_samples
                .back()
                .map_or(0.0, |(_, delay_ms)| *delay_ms),
            slowest_delay_ms_last_minute: telemetry
                .event_loop_samples
                .iter()
                .map(|(_, delay_ms)| *delay_ms)
                .fold(0.0, f64::max),
        };
        MetricsSnapshot {
            requests_total: requests,
            errors_total: self.errors.load(Ordering::Relaxed),
            uptime_seconds: uptime.as_secs(),
            http: HttpSnapshot {
                requests_per_second: rps_window as f64 / uptime.as_secs().clamp(1, 10) as f64,
                requests_per_second_average: if uptime.as_secs_f64() > 0.0 {
                    requests as f64 / uptime.as_secs_f64()
                } else {
                    0.0
                },
                in_flight: self.in_flight.load(Ordering::Relaxed),
                errors_last_minute,
                requests_last_minute,
                status: status_classes,
            },
            status_codes,
            methods,
            latency_ms,
            routes,
            history,
            event_loop,
            system: telemetry.system.clone(),
            cluster: None,
            database: None,
        }
    }

    fn record_telemetry(&self, delay_ms: f64, system: SystemSnapshot) {
        let mut telemetry = self
            .telemetry
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let now = Instant::now();
        while telemetry
            .event_loop_samples
            .front()
            .is_some_and(|(sampled_at, _)| {
                now.duration_since(*sampled_at) > Duration::from_secs(60)
            })
        {
            telemetry.event_loop_samples.pop_front();
        }
        telemetry.event_loop_samples.push_back((now, delay_ms));
        telemetry.system = system;
    }

    fn record(&self, status: StatusCode, method: &str, route: &str, elapsed: Duration) {
        self.requests.fetch_add(1, Ordering::Relaxed);
        if status.is_server_error() {
            self.errors.fetch_add(1, Ordering::Relaxed);
        }
        if let Some(counter) = self.statuses.get(status.as_u16() as usize) {
            counter.fetch_add(1, Ordering::Relaxed);
        }
        if let Some(index) = METHODS.iter().position(|candidate| *candidate == method) {
            self.methods[index].fetch_add(1, Ordering::Relaxed);
        }
        let nanos = duration_nanos(elapsed);
        self.latency_total_nanos.fetch_add(nanos, Ordering::Relaxed);
        self.latency_max_nanos.fetch_max(nanos, Ordering::Relaxed);
        let elapsed_ms = elapsed.as_secs_f64() * 1000.0;
        let bucket = LATENCY_BUCKETS_MS
            .iter()
            .position(|bound| elapsed_ms <= *bound as f64)
            .unwrap_or(LATENCY_BUCKETS_MS.len());
        self.latency_buckets[bucket].fetch_add(1, Ordering::Relaxed);

        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let second = unix_seconds();
        record_history(&mut state.history, second, status, elapsed);
        if let Some(metrics) = state.routes.get(route) {
            metrics.record(status, elapsed);
        } else {
            let key = if state.routes.len() < ROUTE_LIMIT {
                route.to_string()
            } else {
                "(other)".to_string()
            };
            state.routes.entry(key).or_default().record(status, elapsed);
        }
    }
}

fn duration_nanos(duration: Duration) -> u64 {
    duration.as_nanos().min(u64::MAX as u128) as u64
}

fn percentile_ms(histogram: &[u64], share: f64) -> f64 {
    let total = histogram.iter().sum::<u64>();
    if total == 0 {
        return 0.0;
    }
    let target = (total as f64 * share).ceil() as u64;
    let mut seen = 0;
    for (index, count) in histogram.iter().enumerate() {
        seen += count;
        if seen >= target {
            return LATENCY_BUCKETS_MS
                .get(index)
                .copied()
                .unwrap_or(LATENCY_BUCKETS_MS[LATENCY_BUCKETS_MS.len() - 1] * 2)
                as f64;
        }
    }
    0.0
}

fn unix_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn record_history(
    history: &mut [HistoryBucket],
    second: u64,
    status: StatusCode,
    elapsed: Duration,
) {
    let bucket = &mut history[second as usize % history.len()];
    if bucket.second != Some(second) {
        *bucket = HistoryBucket {
            second: Some(second),
            ..HistoryBucket::default()
        };
    }
    bucket.requests += 1;
    if status.is_server_error() {
        bucket.errors += 1;
    }
    bucket.latency_total_nanos += duration_nanos(elapsed);
}

fn history_snapshot(history: &[HistoryBucket], now: u64, seconds: usize) -> HistorySnapshot {
    let seconds = seconds.clamp(1, history.len().saturating_sub(1));
    let mut snapshot = HistorySnapshot {
        seconds,
        requests: Vec::with_capacity(seconds),
        errors: Vec::with_capacity(seconds),
        average_ms: Vec::with_capacity(seconds),
    };
    for second in now.saturating_sub(seconds as u64)..now {
        let bucket = history[second as usize % history.len()];
        if bucket.second == Some(second) {
            snapshot.requests.push(bucket.requests);
            snapshot.errors.push(bucket.errors);
            snapshot.average_ms.push(if bucket.requests == 0 {
                0.0
            } else {
                bucket.latency_total_nanos as f64 / bucket.requests as f64 / 1_000_000.0
            });
        } else {
            snapshot.requests.push(0);
            snapshot.errors.push(0);
            snapshot.average_ms.push(0.0);
        }
    }
    snapshot
}

impl Default for Metrics {
    fn default() -> Self {
        Self::new()
    }
}

pub fn layer(router: Router) -> Router {
    layer_with_state(router, None)
}

pub fn layer_with_database(router: Router, database: Database) -> Router {
    layer_with_state(router, Some(database))
}

fn system_host() -> String {
    std::env::var("HOSTNAME")
        .or_else(|_| std::env::var("COMPUTERNAME"))
        .unwrap_or_else(|_| "localhost".to_string())
}

fn start_telemetry(metrics: &Arc<Metrics>) {
    if metrics
        .telemetry_started
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Relaxed)
        .is_err()
    {
        return;
    }
    let metrics = Arc::clone(metrics);
    tokio::spawn(async move {
        let pid = Pid::from_u32(std::process::id());
        let mut system = System::new();
        let mut disks = Disks::new_with_refreshed_list();
        let mut deadline = tokio::time::Instant::now() + Duration::from_secs(1);
        loop {
            tokio::time::sleep_until(deadline).await;
            let delay_ms = tokio::time::Instant::now()
                .saturating_duration_since(deadline)
                .as_secs_f64()
                * 1000.0;
            system.refresh_processes(ProcessesToUpdate::Some(&[pid]), true);
            let process = system.process(pid);
            let load = System::load_average();
            disks.refresh(true);
            let disk = std::env::current_dir().ok().and_then(|current_dir| {
                disks
                    .list()
                    .iter()
                    .filter(|disk| current_dir.starts_with(disk.mount_point()))
                    .max_by_key(|disk| disk.mount_point().components().count())
            });
            let disk_free_bytes = disk.map(|disk| disk.available_space());
            let disk_free_percent = disk.and_then(|disk| {
                (disk.total_space() > 0)
                    .then(|| 100.0 * disk.available_space() as f64 / disk.total_space() as f64)
            });
            metrics.record_telemetry(
                delay_ms,
                SystemSnapshot {
                    pid: std::process::id(),
                    host: system_host(),
                    cpu_seconds: process.map(|process| process.accumulated_cpu_time() as f64),
                    cpu_percent: process.map(|process| f64::from(process.cpu_usage())),
                    memory_bytes: process.map(|process| process.memory()),
                    load_average: Some([load.one, load.five, load.fifteen]),
                    open_files: process.and_then(|process| process.open_files()),
                    threads: process.and_then(|process| process.tasks().map(|tasks| tasks.len())),
                    disk_free_bytes,
                    disk_free_percent,
                },
            );
            deadline = tokio::time::Instant::now() + Duration::from_secs(1);
        }
    });
}

fn layer_with_state(router: Router, database: Option<Database>) -> Router {
    let state = new_layer_state(database);
    router
        .route("/metrics", get(endpoint).with_state(state.clone()))
        .route("/health", get(health).with_state(state.clone()))
        .layer(middleware::from_fn_with_state(state, record_request))
}

fn new_layer_state(database: Option<Database>) -> MetricsLayerState {
    let host = system_host();
    let pid = std::process::id();
    let process = ProcessMetrics {
        instance: format!("{host}:{pid}"),
        host,
        pid,
        requests_total: 0,
        errors_total: 0,
    };
    MetricsLayerState {
        metrics: Arc::new(Metrics::new()),
        database,
        process,
        publisher_started: Arc::new(AtomicBool::new(false)),
        schema_ready: Arc::new(tokio::sync::OnceCell::new()),
    }
}

fn cluster_table_schema() -> crate::database::TableDefinition {
    use crate::database::{ColumnDefinition, ColumnType, IndexDefinition, TableDefinition};
    TableDefinition::new("nyx_metrics_cluster")
        .column(ColumnDefinition::new("instance", ColumnType::Text).required())
        .column(ColumnDefinition::new("host", ColumnType::Text).required())
        .column(ColumnDefinition::new("pid", ColumnType::BigNumber).required())
        .column(ColumnDefinition::new("updated_at", ColumnType::BigNumber).required())
        .column(ColumnDefinition::new("requests_total", ColumnType::BigNumber).required())
        .column(ColumnDefinition::new("errors_total", ColumnType::BigNumber).required())
        .index(IndexDefinition::new(["instance"]).unique())
}

async fn ensure_cluster_schema(state: &MetricsLayerState) -> Result<(), String> {
    let Some(database) = state.database.as_ref() else {
        return Ok(());
    };
    state
        .schema_ready
        .get_or_try_init(|| async {
            database
                .ensure_schema(&[cluster_table_schema()])
                .await
                .map_err(|error| error.to_string())
        })
        .await
        .map(|_| ())
}

async fn publish_process_metrics(
    database: &Database,
    process: &ProcessMetrics,
) -> Result<(), String> {
    let now = unix_seconds().min(i64::MAX as u64) as i64;
    database
        .execute(
            "INSERT INTO nyx_metrics_cluster \
             (instance, host, pid, updated_at, requests_total, errors_total) \
             VALUES (?, ?, ?, ?, ?, ?) \
             ON CONFLICT(instance) DO UPDATE SET \
             host = excluded.host, pid = excluded.pid, updated_at = excluded.updated_at, \
             requests_total = excluded.requests_total, errors_total = excluded.errors_total",
            &[
                Value::Text(process.instance.clone()),
                Value::Text(process.host.clone()),
                Value::Integer(i64::from(process.pid)),
                Value::Integer(now),
                Value::Integer(process.requests_total.min(i64::MAX as u64) as i64),
                Value::Integer(process.errors_total.min(i64::MAX as u64) as i64),
            ],
        )
        .await
        .map_err(|error| error.to_string())?;
    database
        .execute(
            "DELETE FROM nyx_metrics_cluster WHERE updated_at < ?",
            &[Value::Integer(now.saturating_sub(60))],
        )
        .await
        .map_err(|error| error.to_string())?;
    Ok(())
}

async fn cluster_snapshot(
    state: &MetricsLayerState,
    snapshot: &MetricsSnapshot,
) -> Result<ClusterSnapshot, String> {
    let process = state.process_with(snapshot);
    let Some(database) = state.database.as_ref() else {
        return Ok(cluster_snapshot_from_process(process));
    };
    ensure_cluster_schema(state).await?;
    publish_process_metrics(database, &process).await?;
    let cutoff = unix_seconds().saturating_sub(15).min(i64::MAX as u64) as i64;
    let rows = database
        .fetch_all(
            "SELECT instance, host, pid, requests_total, errors_total \
             FROM nyx_metrics_cluster WHERE updated_at >= ?",
            &[Value::Integer(cutoff)],
        )
        .await
        .map_err(|error| error.to_string())?;
    let mut processes = Vec::with_capacity(rows.len());
    for row in rows {
        processes.push(ProcessMetrics {
            instance: crate::database::text(&row, "instance").map_err(|e| e.to_string())?,
            host: crate::database::text(&row, "host").map_err(|e| e.to_string())?,
            pid: crate::database::integer(&row, "pid").map_err(|e| e.to_string())? as u32,
            requests_total: crate::database::integer(&row, "requests_total")
                .map_err(|e| e.to_string())? as u64,
            errors_total: crate::database::integer(&row, "errors_total")
                .map_err(|e| e.to_string())? as u64,
        });
    }
    processes.sort_by(|left, right| {
        left.host
            .cmp(&right.host)
            .then_with(|| left.pid.cmp(&right.pid))
    });
    Ok(cluster_snapshot_from_processes(processes))
}

fn cluster_snapshot_from_process(process: ProcessMetrics) -> ClusterSnapshot {
    cluster_snapshot_from_processes(vec![process])
}

fn cluster_snapshot_from_processes(mut per_process: Vec<ProcessMetrics>) -> ClusterSnapshot {
    per_process.sort_by(|left, right| {
        left.host
            .cmp(&right.host)
            .then_with(|| left.pid.cmp(&right.pid))
    });
    ClusterSnapshot {
        processes: per_process.len(),
        requests_total: per_process.iter().fold(0, |total, process| {
            total.saturating_add(process.requests_total)
        }),
        errors_total: per_process.iter().fold(0, |total, process| {
            total.saturating_add(process.errors_total)
        }),
        per_process,
    }
}

fn start_publisher(state: &MetricsLayerState) {
    let Some(database) = state.database.clone() else {
        return;
    };
    if state
        .publisher_started
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Relaxed)
        .is_err()
    {
        return;
    }
    let state = state.clone();
    tokio::spawn(async move {
        if let Err(error) = ensure_cluster_schema(&state).await {
            eprintln!("cluster metrics schema initialization failed: {error}");
            state.publisher_started.store(false, Ordering::Release);
            return;
        }
        loop {
            let process = state.process_with(&state.metrics.snapshot());
            if let Err(error) = publish_process_metrics(&database, &process).await {
                eprintln!("cluster metrics publication failed: {error}");
            }
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    });
}

async fn endpoint(
    State(state): State<MetricsLayerState>,
    Query(query): Query<HashMap<String, String>>,
) -> Response {
    let mut snapshot = state.metrics.snapshot();
    if let Some(database) = &state.database {
        let started = Instant::now();
        let reachable = database.fetch_optional("SELECT 1", &[]).await.is_ok();
        let mut database_snapshot = database.metrics_snapshot();
        database_snapshot.reachable = Some(reachable);
        database_snapshot.ping_ms = reachable.then(|| started.elapsed().as_secs_f64() * 1000.0);
        snapshot.database = Some(database_snapshot);
    }
    if query.get("show").map(String::as_str) == Some("cluster") {
        snapshot.cluster = match cluster_snapshot(&state, &snapshot).await {
            Ok(cluster) => Some(cluster),
            Err(error) => {
                eprintln!("cluster metrics collection failed: {error}");
                return (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "Could not collect cluster metrics",
                )
                    .into_response();
            }
        };
    }
    if query.get("format").map(String::as_str) == Some("prometheus") {
        return (
            [(
                header::CONTENT_TYPE,
                "text/plain; version=0.0.4; charset=utf-8",
            )],
            prometheus_text(&snapshot),
        )
            .into_response();
    }
    Json(snapshot).into_response()
}

fn prometheus_text(snapshot: &MetricsSnapshot) -> String {
    let mut output = format!(
        "# HELP nyx_http_requests_total Total HTTP requests.\n\
         # TYPE nyx_http_requests_total counter\n\
         nyx_http_requests_total {}\n\
         # HELP nyx_http_errors_total Total HTTP server errors.\n\
         # TYPE nyx_http_errors_total counter\n\
         nyx_http_errors_total {}\n",
        snapshot.requests_total, snapshot.errors_total
    );
    for (status, count) in &snapshot.status_codes {
        output.push_str(&format!(
            "nyx_http_status_total{{code=\"{status}\"}} {count}\n"
        ));
    }
    for (method, count) in &snapshot.methods {
        output.push_str(&format!(
            "nyx_http_method_total{{method=\"{method}\"}} {count}\n"
        ));
    }
    for route in &snapshot.routes {
        let label = prometheus_label(&route.route);
        output.push_str(&format!(
            "nyx_http_route_requests_total{{route=\"{label}\"}} {}\n\
             nyx_http_route_errors_total{{route=\"{label}\"}} {}\n",
            route.requests, route.errors
        ));
    }
    write_gauge(
        &mut output,
        "nyx_event_loop_delay_milliseconds",
        "Event-loop scheduling delay.",
        snapshot.event_loop.delay_ms,
    );
    write_gauge(
        &mut output,
        "nyx_event_loop_slowest_delay_milliseconds",
        "Slowest event-loop scheduling delay in the last minute.",
        snapshot.event_loop.slowest_delay_ms_last_minute,
    );
    write_gauge(
        &mut output,
        "nyx_http_requests_per_second",
        "Average requests per second over the last ten complete seconds.",
        snapshot.http.requests_per_second,
    );
    write_gauge(
        &mut output,
        "nyx_http_requests_in_flight",
        "Requests currently being handled.",
        snapshot.http.in_flight as f64,
    );
    write_optional_gauge(
        &mut output,
        "nyx_process_cpu_percent",
        "Process CPU utilization percentage.",
        snapshot.system.cpu_percent,
    );
    write_optional_gauge(
        &mut output,
        "nyx_process_memory_bytes",
        "Resident process memory in bytes.",
        snapshot.system.memory_bytes.map(|value| value as f64),
    );
    write_optional_gauge(
        &mut output,
        "nyx_process_open_files",
        "Number of open process files.",
        snapshot.system.open_files.map(|value| value as f64),
    );
    write_optional_gauge(
        &mut output,
        "nyx_process_threads",
        "Number of process threads.",
        snapshot.system.threads.map(|value| value as f64),
    );
    write_optional_gauge(
        &mut output,
        "nyx_disk_free_bytes",
        "Free bytes on the application working-directory volume.",
        snapshot.system.disk_free_bytes.map(|value| value as f64),
    );
    write_optional_gauge(
        &mut output,
        "nyx_disk_free_percent",
        "Free space percentage on the application working-directory volume.",
        snapshot.system.disk_free_percent,
    );
    if let Some(database) = &snapshot.database {
        output.push_str(&format!(
            "# HELP nyx_database_queries_total Database queries recorded.\n\
             # TYPE nyx_database_queries_total counter\n\
             nyx_database_queries_total {}\n\
             # HELP nyx_database_query_errors_total Failed database queries recorded.\n\
             # TYPE nyx_database_query_errors_total counter\n\
             nyx_database_query_errors_total {}\n\
             # HELP nyx_database_slow_queries_total Queries slower than 250 ms.\n\
             # TYPE nyx_database_slow_queries_total counter\n\
             nyx_database_slow_queries_total {}\n",
            database.queries_total, database.query_errors, database.slow_queries
        ));
        write_gauge(
            &mut output,
            "nyx_database_average_query_milliseconds",
            "Average database query latency.",
            database.average_query_ms,
        );
        write_optional_gauge(
            &mut output,
            "nyx_database_reachable",
            "Whether the database answered SELECT 1.",
            database
                .reachable
                .map(|reachable| if reachable { 1.0 } else { 0.0 }),
        );
        write_optional_gauge(
            &mut output,
            "nyx_database_ping_milliseconds",
            "Database SELECT 1 latency.",
            database.ping_ms,
        );
    }
    output
}

fn write_gauge(output: &mut String, name: &str, help: &str, value: f64) {
    output.push_str(&format!(
        "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {value}\n"
    ));
}

fn write_optional_gauge(output: &mut String, name: &str, help: &str, value: Option<f64>) {
    if let Some(value) = value {
        write_gauge(output, name, help, value);
    }
}

fn prometheus_label(value: &str) -> String {
    value
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', "\\n")
}

async fn health(State(state): State<MetricsLayerState>) -> Response {
    let (database_reachable, database_ping_ms) = match &state.database {
        Some(database) => {
            let started = Instant::now();
            let reachable = database.fetch_optional("SELECT 1", &[]).await.is_ok();
            (
                Some(reachable),
                reachable.then(|| started.elapsed().as_secs_f64() * 1000.0),
            )
        }
        None => (None, None),
    };
    let snapshot = state.metrics.snapshot();
    let health = health_snapshot(
        &snapshot,
        database_reachable,
        database_ping_ms,
        state.metrics.started.elapsed().as_secs(),
    );
    let status = if health.status == "failing" {
        StatusCode::SERVICE_UNAVAILABLE
    } else {
        StatusCode::OK
    };
    (status, Json(health)).into_response()
}

fn health_snapshot(
    snapshot: &MetricsSnapshot,
    database_reachable: Option<bool>,
    database_ping_ms: Option<f64>,
    uptime_seconds: u64,
) -> HealthSnapshot {
    let mut reasons = Vec::new();
    let mut failing = false;
    if database_reachable == Some(false) {
        reasons.push("the database does not answer".to_string());
        failing = true;
    }
    if database_ping_ms.is_some_and(|ping_ms| ping_ms > 250.0) {
        reasons.push("the database is slow (SELECT 1 took over 250 ms)".to_string());
    }
    if snapshot.event_loop.slowest_delay_ms_last_minute > 250.0 {
        reasons.push(format!(
            "event-loop delay exceeded 250 ms ({:.0} ms)",
            snapshot.event_loop.slowest_delay_ms_last_minute
        ));
    }
    let recent_requests = snapshot.history.requests.iter().sum::<u64>();
    let recent_errors = snapshot.history.errors.iter().sum::<u64>();
    if recent_requests >= 20 && recent_errors.saturating_mul(20) > recent_requests {
        reasons.push(format!(
            "more than 5% of recent requests failed with 5xx ({recent_errors} of {recent_requests})"
        ));
    }
    if snapshot.latency_ms.p95 > 2500.0 {
        reasons.push("p95 request latency is above 2.5 seconds".to_string());
    }
    if snapshot
        .system
        .disk_free_percent
        .is_some_and(|free| free < 5.0)
    {
        reasons.push("less than 5% disk space is free".to_string());
    }
    HealthSnapshot {
        status: if failing {
            "failing"
        } else if reasons.is_empty() {
            "ok"
        } else {
            "degraded"
        },
        uptime_seconds,
        reasons,
    }
}

async fn record_request(
    State(state): State<MetricsLayerState>,
    request: Request<Body>,
    next: Next,
) -> Response {
    start_telemetry(&state.metrics);
    start_publisher(&state);
    state.metrics.in_flight.fetch_add(1, Ordering::Relaxed);
    let _in_flight = InFlightGuard(&state.metrics.in_flight);
    let method = request.method().as_str().to_string();
    let route = request
        .extensions()
        .get::<MatchedPath>()
        .map(|matched| matched.as_str().to_string())
        .unwrap_or_else(|| "(unmatched)".to_string());
    let started = Instant::now();
    let response = next.run(request).await;
    state
        .metrics
        .record(response.status(), &method, &route, started.elapsed());
    response
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{body::to_bytes, routing::get};
    use tower::ServiceExt;

    #[test]
    fn status_classes_are_counted_atomically() {
        let metrics = Metrics::new();
        metrics.record(StatusCode::OK, "GET", "/ok", Duration::from_millis(1));
        metrics.record(
            StatusCode::NOT_FOUND,
            "GET",
            "/missing",
            Duration::from_millis(2),
        );
        metrics.record(
            StatusCode::INTERNAL_SERVER_ERROR,
            "POST",
            "/failure",
            Duration::from_millis(3),
        );
        let snapshot = metrics.snapshot();
        assert_eq!(snapshot.requests_total, 3);
        assert_eq!(snapshot.errors_total, 1);
        assert_eq!(snapshot.http.status["1xx"], 0);
        assert_eq!(snapshot.http.status["2xx"], 1);
        assert_eq!(snapshot.http.status["4xx"], 1);
        assert_eq!(snapshot.http.status["5xx"], 1);
        assert_eq!(snapshot.status_codes.get(&200), Some(&1));
        assert_eq!(snapshot.status_codes.get(&404), Some(&1));
        assert_eq!(snapshot.status_codes.get(&500), Some(&1));
        assert_eq!(snapshot.methods.get("GET"), Some(&2));
        assert_eq!(snapshot.methods.get("POST"), Some(&1));
        assert_eq!(snapshot.latency_ms.average, 2.0);
        assert_eq!(snapshot.latency_ms.p50, 2.0);
        assert_eq!(snapshot.latency_ms.p95, 5.0);
        assert_eq!(snapshot.latency_ms.slowest, 3.0);
        assert_eq!(snapshot.routes.len(), 3);
    }

    #[test]
    fn telemetry_snapshot_exposes_event_loop_and_process_metrics() {
        let metrics = Metrics::new();
        metrics.record_telemetry(
            12.5,
            SystemSnapshot {
                pid: 123,
                host: "test-host".to_string(),
                cpu_seconds: Some(1.5),
                cpu_percent: Some(2.0),
                memory_bytes: Some(4096),
                load_average: Some([0.1, 0.2, 0.3]),
                open_files: Some(4),
                threads: Some(3),
                disk_free_bytes: Some(8192),
                disk_free_percent: Some(50.0),
            },
        );
        let snapshot = metrics.snapshot();
        assert_eq!(snapshot.event_loop.delay_ms, 12.5);
        assert_eq!(snapshot.event_loop.slowest_delay_ms_last_minute, 12.5);
        assert_eq!(snapshot.system.pid, 123);
        assert_eq!(snapshot.system.memory_bytes, Some(4096));
        assert_eq!(snapshot.system.load_average, Some([0.1, 0.2, 0.3]));
        assert_eq!(snapshot.system.open_files, Some(4));
        assert_eq!(snapshot.system.threads, Some(3));
        assert_eq!(snapshot.system.disk_free_percent, Some(50.0));
    }

    #[test]
    fn exports_metrics_in_prometheus_text_format() {
        let metrics = Metrics::new();
        metrics.record(
            StatusCode::OK,
            "GET",
            "/users/{id}",
            Duration::from_millis(1),
        );
        let text = prometheus_text(&metrics.snapshot());
        assert!(text.contains("nyx_http_requests_total 1"));
        assert!(text.contains("nyx_http_status_total{code=\"200\"} 1"));
        assert!(text.contains("nyx_http_method_total{method=\"GET\"} 1"));
        assert!(text.contains("nyx_http_route_requests_total{route=\"/users/{id}\"} 1"));
        assert!(text.contains("nyx_event_loop_delay_milliseconds 0"));
    }

    #[test]
    fn history_excludes_the_current_second_and_keeps_gaps_zeroed() {
        let mut history = vec![HistoryBucket::default(); HISTORY_SECONDS];
        record_history(&mut history, 98, StatusCode::OK, Duration::from_millis(12));
        record_history(
            &mut history,
            98,
            StatusCode::INTERNAL_SERVER_ERROR,
            Duration::from_millis(24),
        );
        record_history(&mut history, 100, StatusCode::OK, Duration::from_millis(99));

        let snapshot = history_snapshot(&history, 101, 3);
        assert_eq!(snapshot.seconds, 3);
        assert_eq!(snapshot.requests, [2, 0, 1]);
        assert_eq!(snapshot.errors, [1, 0, 0]);
        assert_eq!(snapshot.average_ms, [18.0, 0.0, 99.0]);
    }

    #[tokio::test]
    async fn cluster_metrics_aggregate_live_processes_from_shared_database() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let mut first = new_layer_state(Some(database.clone()));
        first.process.instance = "host-a:1001".to_string();
        first.process.host = "host-a".to_string();
        first.process.pid = 1001;
        first
            .metrics
            .record(StatusCode::OK, "GET", "/one", Duration::from_millis(4));
        let first_snapshot = first.metrics.snapshot();
        assert_eq!(
            cluster_snapshot(&first, &first_snapshot)
                .await
                .unwrap()
                .processes,
            1
        );

        let mut second = new_layer_state(Some(database));
        second.process.instance = "host-b:2002".to_string();
        second.process.host = "host-b".to_string();
        second.process.pid = 2002;
        second.metrics.record(
            StatusCode::INTERNAL_SERVER_ERROR,
            "POST",
            "/two",
            Duration::from_millis(8),
        );
        let cluster = cluster_snapshot(&second, &second.metrics.snapshot())
            .await
            .unwrap();
        assert_eq!(cluster.processes, 2);
        assert_eq!(cluster.requests_total, 2);
        assert_eq!(cluster.errors_total, 1);
        assert_eq!(
            cluster
                .per_process
                .iter()
                .map(|process| process.instance.as_str())
                .collect::<Vec<_>>(),
            ["host-a:1001", "host-b:2002"]
        );
    }

    #[test]
    fn health_fails_for_unreachable_database_and_degrades_for_recent_errors() {
        let metrics = Metrics::new();
        let mut snapshot = metrics.snapshot();
        let failed_database = health_snapshot(&snapshot, Some(false), None, 1);
        assert_eq!(failed_database.status, "failing");
        assert_eq!(failed_database.reasons.len(), 1);

        snapshot.history.requests = vec![100];
        snapshot.history.errors = vec![6];
        let degraded = health_snapshot(&snapshot, Some(true), Some(4.0), 1);
        assert_eq!(degraded.status, "degraded");
        assert!(degraded.reasons[0].contains("5%"));
    }

    #[tokio::test]
    async fn middleware_aggregates_dynamic_paths_by_route_pattern() {
        let app = layer(Router::new().route("/users/{id}", get(|| async { "ok" })));
        for path in ["/users/123", "/users/456"] {
            let response = app
                .clone()
                .oneshot(Request::builder().uri(path).body(Body::empty()).unwrap())
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
        }

        let response = app
            .oneshot(
                Request::builder()
                    .uri("/metrics?show=cluster")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let body = to_bytes(response.into_body(), 16 * 1024).await.unwrap();
        let snapshot: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(snapshot["requests_total"], 2);
        assert_eq!(snapshot["routes"][0]["route"], "/users/{id}");
        assert_eq!(snapshot["routes"][0]["requests"], 2);
        assert_eq!(snapshot["routes"][0]["errors"], 0);
        assert_eq!(snapshot["history"]["seconds"], 60);
        assert_eq!(
            snapshot["history"]["requests"].as_array().unwrap().len(),
            60
        );
        assert_eq!(snapshot["cluster"]["processes"], 1);
        assert_eq!(snapshot["cluster"]["requests_total"], 2);
        assert_eq!(snapshot["system"]["pid"], std::process::id());
        assert!(snapshot["event_loop"]["delay_ms"].is_number());
    }
}
