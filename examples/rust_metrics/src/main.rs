use nyx::{
    axum::{
        extract::{Path, State},
        http::StatusCode,
        response::{Html, IntoResponse},
        routing::get,
    },
    database::{ColumnDefinition, ColumnType, Database, TableDefinition, Value},
    App, Router,
};
use std::{error::Error, sync::Arc, time::Duration};

const DASHBOARD: &str = r##"<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pulse - Nyx metrics</title>
<style>
body{font:15px/1.45 system-ui,sans-serif;margin:0;background:#0f1419;color:#e6e9ed}
header{padding:.8em 1.2em;background:#161d25}main{max-width:70em;margin:1em auto;padding:0 1em}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(11em,1fr));gap:.8em}
.tile,.panel{background:#161d25;border-radius:8px;padding:.8em 1em;margin:.8em 0}
.label,.muted{color:#8b98a5}.value{font-size:1.6em;font-weight:600}
button,select{font:inherit;padding:.45em .8em;border-radius:5px;border:1px solid #34475c;background:#1d2a38;color:#e6e9ed}
canvas{width:100%;height:180px}a{color:#5eb0ff}
</style>
</head>
<body>
<header><b>Pulse</b> <span class="muted">live metrics for this Nyx process</span></header>
<main>
<div class="panel">
<b>Generate demo traffic</b>
<select id="kind"><option value="all">mixed traffic</option><option value="fast">fast</option>
<option value="slow">slow (150 ms)</option><option value="database">database</option>
<option value="missing">404 errors</option><option value="error">500 errors</option></select>
<select id="rate"><option>20</option><option selected>100</option><option>400</option></select>
<button id="start">Start for 15 seconds</button><button id="stop">Stop</button>
<span id="traffic" class="muted"></span>
</div>
<div class="tiles">
<div class="tile"><div class="label">Requests</div><div class="value" id="requests">-</div></div>
<div class="tile"><div class="label">Server errors</div><div class="value" id="errors">-</div></div>
<div class="tile"><div class="label">Uptime</div><div class="value"><span id="uptime">-</span> s</div></div>
<div class="tile"><div class="label">Status codes</div><div class="value" id="statuses">-</div></div>
</div>
<div class="panel"><b>Requests per second · last 60 seconds</b><canvas id="chart"></canvas></div>
<p class="muted">Machine-readable metrics: <a href="/metrics">JSON</a> ·
<a href="/metrics?format=prometheus">Prometheus</a> ·
<a href="/metrics?show=cluster">cluster</a> · <a href="/health">health</a></p>
</main>
<script>
var points=[],timer=null,stopAt=0;
function refresh(){
  fetch("/metrics").then(function(r){return r.json()}).then(function(m){
    document.getElementById("requests").textContent=m.requests_total.toLocaleString();
    document.getElementById("errors").textContent=m.errors_total.toLocaleString();
    document.getElementById("uptime").textContent=m.uptime_seconds;
    document.getElementById("statuses").textContent=Object.keys(m.status_codes).sort().map(function(k){
      return k+": "+m.status_codes[k]
    }).join(" · ")||"none";
    var now=Date.now(),last=points.length?points[points.length-1]:null;
    points.push({time:now,count:m.requests_total,errors:m.errors_total});
    points=points.filter(function(p){return now-p.time<60000});
    draw();
    if(last&&now>last.time){document.getElementById("requests").title=
      ((m.requests_total-last.count)*1000/(now-last.time)).toFixed(1)+" requests/second"}
  }).catch(function(){});
}
function draw(){
  var c=document.getElementById("chart"),scale=window.devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;
  c.width=w*scale;c.height=h*scale;var x=c.getContext("2d");x.scale(scale,scale);x.clearRect(0,0,w,h);
  if(points.length<2)return;
  var base=points[0].count,peak=1;
  points.forEach(function(p,i){if(i)peak=Math.max(peak,p.count-points[i-1].count)});
  function line(key,color){x.beginPath();points.forEach(function(p,i){
    var prior=i?points[i-1][key]:p[key],v=Math.max(0,p[key]-prior);
    var px=i*w/(points.length-1),py=h-8-v/peak*(h-22);
    if(!i)x.moveTo(px,py);else x.lineTo(px,py)
  });x.strokeStyle=color;x.lineWidth=2;x.stroke()}
  x.fillStyle="#8b98a5";x.font="11px system-ui";x.fillText("peak "+peak+" req/s",4,12);
  line("count","#5eb0ff");line("errors","#ff6b6b");
}
function stop(){if(timer){clearInterval(timer);timer=null}document.getElementById("traffic").textContent=""}
document.getElementById("stop").onclick=stop;
document.getElementById("start").onclick=function(){
  stop();var selected=document.getElementById("kind").value;
  var kinds=selected==="all"?["fast","fast","fast","slow","database","missing","error"]:[selected];
  var rate=Number(document.getElementById("rate").value);stopAt=Date.now()+15000;
  timer=setInterval(function(){
    if(Date.now()>stopAt){stop();return}
    for(var i=0;i<rate/10;i++){
      var kind=kinds[Math.floor(Math.random()*kinds.length)];
      fetch("/work/"+kind).catch(function(){})
    }
  },100);document.getElementById("traffic").textContent="sending traffic for 15 seconds"
};
refresh();setInterval(refresh,1000);window.addEventListener("resize",draw);
</script>
</body></html>"##;

#[derive(Clone)]
struct AppState {
    database: Database,
}

async fn dashboard() -> Html<&'static str> {
    Html(DASHBOARD)
}

async fn work(
    State(state): State<Arc<AppState>>,
    Path(kind): Path<String>,
) -> Result<impl IntoResponse, (StatusCode, String)> {
    match kind.as_str() {
        "fast" => Ok((StatusCode::OK, "ok".to_string())),
        "slow" => {
            nyx::tokio::time::sleep(Duration::from_millis(150)).await;
            Ok((StatusCode::OK, "slow ok".to_string()))
        }
        "database" => {
            state
                .database
                .execute(
                    "INSERT INTO visits (note, created) VALUES (?, ?)",
                    &[
                        Value::Text("demo visit".to_string()),
                        Value::Integer(
                            std::time::SystemTime::now()
                                .duration_since(std::time::UNIX_EPOCH)
                                .map_err(|error| {
                                    (StatusCode::INTERNAL_SERVER_ERROR, error.to_string())
                                })?
                                .as_secs() as i64,
                        ),
                    ],
                )
                .await
                .map_err(database_error)?;
            let row = state
                .database
                .fetch_optional("SELECT COUNT(*) AS count FROM visits", &[])
                .await
                .map_err(database_error)?
                .ok_or_else(|| {
                    (
                        StatusCode::INTERNAL_SERVER_ERROR,
                        "database count returned no row".to_string(),
                    )
                })?;
            let count = nyx::database::integer(&row, "count").map_err(database_error)?;
            Ok((StatusCode::OK, format!("{{\"visits\":{count}}}")))
        }
        "error" => Err((
            StatusCode::INTERNAL_SERVER_ERROR,
            "demo failure".to_string(),
        )),
        "missing" => Ok((StatusCode::NOT_FOUND, "nothing here".to_string())),
        _ => Err((StatusCode::NOT_FOUND, "unknown demo route".to_string())),
    }
}

fn database_error(error: impl std::fmt::Display) -> (StatusCode, String) {
    eprintln!("metrics example database request failed: {error}");
    (
        StatusCode::INTERNAL_SERVER_ERROR,
        "database demo failed".to_string(),
    )
}

#[nyx::tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    let database_url = std::env::var("DATABASE_URL").ok();
    let database = Database::connect(database_url.as_deref(), "pulse.db", false).await?;
    database
        .ensure_schema(&[TableDefinition::new("visits")
            .column(ColumnDefinition::new("note", ColumnType::Text).required())
            .column(ColumnDefinition::new("created", ColumnType::BigNumber).required())])
        .await?;
    let metrics_database = database.clone();
    let state = Arc::new(AppState { database });
    let router = Router::new()
        .route("/", get(dashboard))
        .route("/work/{kind}", get(work))
        .with_state(state);
    App::from_router(router)
        .with_compression()
        .with_metrics_and_database(metrics_database)
        .run_async()
        .await?;
    Ok(())
}
