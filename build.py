#!/usr/bin/env python3
"""Build the Nyx project and every Rust example for local testing."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import List, Optional


def cargo_executable() -> Optional[str]:
    configured = os.environ.get("CARGO")
    if configured:
        return configured

    available = shutil.which("cargo")
    if available:
        return available

    home = os.environ.get("CARGO_HOME")
    if not home:
        user_home = os.environ.get("USERPROFILE") or os.environ.get("HOME")
        if user_home:
            home = str(Path(user_home) / ".cargo")
    if home:
        executable = "cargo.exe" if os.name == "nt" else "cargo"
        candidate = Path(home) / "bin" / executable
        if candidate.is_file():
            return str(candidate)
    return None


def binary_paths(
    cargo: str, manifest: Path, repository: Path, environment: dict
) -> List[Path]:
    result = subprocess.run(
        [
            cargo,
            "metadata",
            "--no-deps",
            "--format-version",
            "1",
            "--manifest-path",
            str(manifest),
        ],
        cwd=repository,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        sys.stderr.write(result.stderr)
        return []

    metadata = json.loads(result.stdout)
    manifest_path = manifest.resolve()
    package = next(
        (
            package
            for package in metadata["packages"]
            if Path(package["manifest_path"]).resolve() == manifest_path
        ),
        None,
    )
    if package is None:
        return []

    target_directory = Path(metadata["target_directory"]) / "debug"
    outputs = []
    for target in package["targets"]:
        if "bin" in target["kind"]:
            path = target_directory / target["name"]
            if os.name == "nt":
                path = Path(str(path) + ".exe")
            outputs.append(path)
    return outputs


def main() -> int:
    repository = Path(__file__).resolve().parent
    manifests = sorted((repository / "examples").glob("*/Cargo.toml"))
    if not manifests:
        print("No example Cargo.toml files found under examples/", file=sys.stderr)
        return 1

    cargo = cargo_executable()
    if not cargo:
        print(
            "Cargo not found; install Rust or add Cargo to PATH.",
            file=sys.stderr,
        )
        return 1

    environment = os.environ.copy()
    environment.setdefault("CARGO_TARGET_DIR", str(repository / "target"))
    projects = [("Nyx framework and tools", repository / "Cargo.toml")]
    projects.extend((manifest.parent.name, manifest) for manifest in manifests)
    for name, manifest in projects:
        print("Building {}...".format(name), flush=True)
        # Only the framework is built --locked. An example's Cargo.lock also records the framework's version,
        # so it is "out of date" after every version bump and Cargo has to be allowed to update it.
        locked = ["--locked"] if manifest == repository / "Cargo.toml" else []
        result = subprocess.run(
            [
                cargo,
                "build",
                *locked,
                "--all-targets",
                "--manifest-path",
                str(manifest),
            ],
            cwd=repository,
            env=environment,
            check=False,
        )
        if result.returncode:
            print(
                "Build failed for {} (exit status {})".format(name, result.returncode),
                file=sys.stderr,
            )
            return result.returncode
        outputs = binary_paths(cargo, manifest, repository, environment)
        if not outputs:
            print(
                "Could not locate a built executable for {}.".format(name),
                file=sys.stderr,
            )
            return 1
        for output in outputs:
            print("  Executable: {}".format(output), flush=True)

    print(
        "All repository targets and examples built. "
        "Example binaries are server executables, not GUI apps: run one from a "
        "terminal, then open http://127.0.0.1:8000."
    )
    print(
        "Session-based debug examples generate a temporary key automatically; release builds require "
        "NYX_SESSION_SECRET. If port 8000 is occupied, debug apps choose an available port automatically."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
