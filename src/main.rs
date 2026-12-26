use clap::{Parser, Subcommand};
use std::{
    fs, io,
    path::{Path, PathBuf},
    process::Command as ProcessCommand,
};

const STARTER_RUNTIME_SOURCE: &str = include_str!("lib.rs");
const STARTER_ACCOUNTS_SOURCE: &str = include_str!("accounts.rs");
const STARTER_CACHE_SOURCE: &str = include_str!("cache.rs");
const STARTER_DATABASE_SOURCE: &str = include_str!("database.rs");
const STARTER_EVENTS_SOURCE: &str = include_str!("events.rs");
const STARTER_JOBS_SOURCE: &str = include_str!("jobs.rs");
const STARTER_METRICS_SOURCE: &str = include_str!("metrics.rs");
const STARTER_SESSION_SOURCE: &str = include_str!("session.rs");
const STARTER_UPLOAD_SOURCE: &str = include_str!("upload.rs");

#[derive(Parser, Debug)]
#[command(name = "nyx", version, about = "Build and run native Rust Nyx apps")]
struct Args {
    #[command(subcommand)]
    command: Option<Command>,
    /// Cargo project to run
    project: Option<PathBuf>,
    #[arg(long, default_value = "127.0.0.1", global = true)]
    host: String,
    #[arg(long, default_value_t = 8000, global = true)]
    port: u16,
    #[arg(long)]
    init: bool,
}

#[derive(Subcommand, Debug)]
enum Command {
    /// Compile a standalone Rust app executable
    Build {
        /// A Cargo project directory or Cargo.toml path
        project: PathBuf,
        /// Output executable path (defaults to dist/<app-name>[.exe])
        #[arg(short, long)]
        output: Option<PathBuf>,
        /// Rust target triple to build for
        #[arg(long)]
        target: Option<String>,
    },
    /// Run a Rust app project with Cargo
    Run {
        /// A Cargo project directory or Cargo.toml path
        project: PathBuf,
    },
}

fn project_manifest(project: &Path) -> io::Result<PathBuf> {
    if matches!(
        project.extension().and_then(|extension| extension.to_str()),
        Some("nyx" | "pyp")
    ) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Nyx apps use Rust Cargo projects now; create one with `nyx --init` and provide its Cargo.toml",
        ));
    }
    let manifest = if project.is_dir() {
        project.join("Cargo.toml")
    } else {
        project.to_path_buf()
    };
    if !manifest.is_file() || manifest.file_name().is_none_or(|name| name != "Cargo.toml") {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!(
                "expected a Rust project directory or Cargo.toml: {}",
                project.display()
            ),
        ));
    }
    Ok(manifest)
}

fn cargo_executable() -> PathBuf {
    if let Some(cargo) = std::env::var_os("CARGO") {
        let cargo = PathBuf::from(cargo);
        if cargo.is_file() || cargo.components().count() > 1 {
            return cargo;
        }
    }
    let home = std::env::var_os("CARGO_HOME")
        .map(PathBuf::from)
        .or_else(|| {
            std::env::var_os("USERPROFILE")
                .or_else(|| std::env::var_os("HOME"))
                .map(PathBuf::from)
                .map(|path| path.join(".cargo"))
        });
    if let Some(home) = home {
        let cargo = home.join("bin").join("cargo");
        #[cfg(windows)]
        let cargo = cargo.with_extension("exe");
        if cargo.is_file() {
            return cargo;
        }
    }
    PathBuf::from("cargo")
}

fn project_details(manifest: &Path) -> io::Result<(PathBuf, String)> {
    let output = ProcessCommand::new(cargo_executable())
        .arg("metadata")
        .arg("--format-version")
        .arg("1")
        .arg("--no-deps")
        .arg("--manifest-path")
        .arg(manifest)
        .output()?;
    if !output.status.success() {
        return Err(io::Error::other(format!(
            "cargo metadata failed:\n{}",
            String::from_utf8_lossy(&output.stderr)
        )));
    }
    let metadata: serde_json::Value = serde_json::from_slice(&output.stdout)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
    let expected_manifest = fs::canonicalize(manifest)?;
    let package = metadata["packages"]
        .as_array()
        .and_then(|packages| {
            packages.iter().find(|package| {
                package["manifest_path"]
                    .as_str()
                    .and_then(|path| fs::canonicalize(path).ok())
                    .is_some_and(|path| path == expected_manifest)
            })
        })
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                "Cargo metadata did not include the requested package",
            )
        })?;
    let package_name = package["name"]
        .as_str()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Cargo package has no name"))?;
    let binary_targets = package["targets"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|target| {
            target["kind"]
                .as_array()
                .is_some_and(|kinds| kinds.iter().any(|kind| kind == "bin"))
        })
        .collect::<Vec<_>>();
    let binary = binary_targets
        .iter()
        .copied()
        .find(|target| target["name"].as_str() == Some(package_name))
        .or_else(|| (binary_targets.len() == 1).then(|| binary_targets[0]))
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                "Rust app must have one binary target or a binary matching the package name",
            )
        })?;
    let binary_name = binary["name"]
        .as_str()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Cargo binary has no name"))?
        .to_string();
    let target_directory = metadata["target_directory"].as_str().ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            "Cargo metadata has no target directory",
        )
    })?;
    Ok((PathBuf::from(target_directory), binary_name))
}

fn build_project(
    project: &Path,
    output: Option<PathBuf>,
    target: Option<String>,
) -> io::Result<()> {
    let manifest = project_manifest(project)?;
    let (target_directory, binary_name) = project_details(&manifest)?;
    let mut command = ProcessCommand::new(cargo_executable());
    command
        .arg("build")
        .arg("--release")
        .arg("--manifest-path")
        .arg(&manifest)
        .arg("--bin")
        .arg(&binary_name);
    if let Some(target) = &target {
        validate_target_triple(target)?;
        command.arg("--target").arg(target);
    }
    let build = command.output()?;
    if !build.status.success() {
        return Err(io::Error::other(format!(
            "cargo build failed:\n{}{}",
            String::from_utf8_lossy(&build.stdout),
            String::from_utf8_lossy(&build.stderr)
        )));
    }
    let binary_path = target_binary_path(&target_directory, &binary_name, target.as_deref())?;
    let default_output = manifest
        .parent()
        .unwrap_or(Path::new("."))
        .join("dist")
        .join(executable_name(&binary_name, target.as_deref()));
    let output = output.unwrap_or(default_output);
    if let Some(parent) = output
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
    {
        fs::create_dir_all(parent)?;
    }
    fs::copy(&binary_path, &output)?;
    println!("built {}", output.display());
    Ok(())
}

fn validate_target_triple(target: &str) -> io::Result<()> {
    let valid = target.split('-').count() >= 2
        && target.split('-').all(|part| {
            !part.is_empty()
                && part
                    .chars()
                    .all(|character| character.is_ascii_alphanumeric() || character == '_')
        });
    if valid {
        Ok(())
    } else {
        Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "target must be a Rust target triple, not a path or custom JSON target",
        ))
    }
}

fn target_is_windows(target: Option<&str>) -> bool {
    target.map_or(cfg!(windows), |target| {
        target.split('-').any(|component| component == "windows")
    })
}

fn executable_name(binary_name: &str, target: Option<&str>) -> String {
    if target_is_windows(target) {
        format!("{binary_name}.exe")
    } else {
        binary_name.to_string()
    }
}

fn target_binary_path(
    target_directory: &Path,
    binary_name: &str,
    target: Option<&str>,
) -> io::Result<PathBuf> {
    let mut path = target_directory.to_path_buf();
    if let Some(target) = target {
        validate_target_triple(target)?;
        path.push(target);
    }
    path.push("release");
    path.push(executable_name(binary_name, target));
    Ok(path)
}

fn run_project(project: &Path, host: &str, port: u16) -> io::Result<()> {
    let manifest = project_manifest(project)?;
    let status = ProcessCommand::new(cargo_executable())
        .arg("run")
        .arg("--manifest-path")
        .arg(manifest)
        .env("NYX_HOST", host)
        .env("NYX_PORT", port.to_string())
        .status()?;
    if !status.success() {
        return Err(io::Error::other(format!("cargo run exited with {status}")));
    }
    Ok(())
}

fn starter_project(root: &Path) -> io::Result<()> {
    if root.exists() {
        return Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            format!("{} already exists", root.display()),
        ));
    }
    let source = r#"use nyx::{routing::get, App};

fn main() -> std::io::Result<()> {
    App::new()
        .route("/", get(|| async { "Hello from Nyx!" }))
        .run()
}
"#;
    let runtime_source = root.join("nyx-runtime").join("src");
    fs::create_dir_all(root.join("src"))?;
    fs::create_dir_all(&runtime_source)?;
    fs::write(
        root.join("Cargo.toml"),
        "[package]\nname = \"nyx-app\"\nversion = \"0.1.0\"\nedition = \"2021\"\n\n[dependencies]\nnyx = { package = \"nyx-runtime\", path = \"nyx-runtime\" }\n",
    )?;
    fs::write(root.join("src").join("main.rs"), source)?;
    fs::write(
        root.join("nyx-runtime").join("Cargo.toml"),
        "[package]\nname = \"nyx-runtime\"\nversion = \"3.3.1\"\nedition = \"2021\"\n\n[dependencies]\nargon2 = \"0.5\"\nasync-stream = \"0.3\"\naxum = { version = \"0.8\", features = [\"multipart\", \"ws\"] }\naxum-server = { version = \"0.9\", default-features = false, features = [\"tls-rustls-ring\"] }\nbase64 = \"0.22\"\nfutures-util = \"0.3\"\nhmac = \"0.12\"\nrand_core = { version = \"0.6\", features = [\"getrandom\"] }\nserde = { version = \"1\", features = [\"derive\"] }\nserde_json = \"1\"\n        sha2 = \"0.10\"\nsqlx = { version = \"0.8\", default-features = false, features = [\"any\", \"runtime-tokio-rustls\", \"sqlite\", \"postgres\"] }\n        sysinfo = { version = \"0.37\", default-features = false, features = [\"disk\", \"system\"] }\nthiserror = \"2\"\n        tokio = { version = \"1\", features = [\"fs\", \"macros\", \"rt-multi-thread\", \"net\", \"signal\", \"sync\", \"time\"] }\ntower-http = { version = \"0.6\", features = [\"compression-gzip\", \"fs\"] }\nuuid = { version = \"1\", features = [\"v4\"] }\n",
    )?;
    fs::write(runtime_source.join("lib.rs"), STARTER_RUNTIME_SOURCE)?;
    fs::write(runtime_source.join("accounts.rs"), STARTER_ACCOUNTS_SOURCE)?;
    fs::write(runtime_source.join("cache.rs"), STARTER_CACHE_SOURCE)?;
    fs::write(runtime_source.join("database.rs"), STARTER_DATABASE_SOURCE)?;
    fs::write(runtime_source.join("events.rs"), STARTER_EVENTS_SOURCE)?;
    fs::write(runtime_source.join("jobs.rs"), STARTER_JOBS_SOURCE)?;
    fs::write(runtime_source.join("metrics.rs"), STARTER_METRICS_SOURCE)?;
    fs::write(runtime_source.join("session.rs"), STARTER_SESSION_SOURCE)?;
    fs::write(runtime_source.join("upload.rs"), STARTER_UPLOAD_SOURCE)?;
    fs::write(root.join(".gitignore"), "/target\n/dist\n")?;
    Ok(())
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args = Args::parse();
    match args.command {
        Some(Command::Build {
            project,
            output,
            target,
        }) => {
            build_project(&project, output, target)?;
        }
        Some(Command::Run { project }) => {
            run_project(&project, &args.host, args.port)?;
        }
        None if args.init => {
            let project = args.project.unwrap_or_else(|| PathBuf::from("nyx-app"));
            starter_project(&project)?;
            println!(
                "created {} - run: nyx run {}",
                project.display(),
                project.display()
            );
        }
        None => {
            let project = args.project.ok_or_else(|| {
                io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "specify a Cargo project, or create one with `nyx --init <directory>`",
                )
            })?;
            run_project(&project, &args.host, args.port)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn target_binary_path_uses_target_triple_and_os_extension() {
        let windows = target_binary_path(
            Path::new("target"),
            "my-app",
            Some("x86_64-pc-windows-msvc"),
        )
        .unwrap();
        assert!(windows.ends_with(
            Path::new("x86_64-pc-windows-msvc")
                .join("release")
                .join("my-app.exe")
        ));

        let linux = target_binary_path(
            Path::new("target"),
            "my-app",
            Some("x86_64-unknown-linux-gnu"),
        )
        .unwrap();
        assert!(linux.ends_with(
            Path::new("x86_64-unknown-linux-gnu")
                .join("release")
                .join("my-app")
        ));
    }

    #[test]
    fn rejects_target_paths_instead_of_triples() {
        assert!(validate_target_triple("../x86_64-unknown-linux-gnu").is_err());
        assert!(validate_target_triple("custom-target.json").is_err());
    }
}
