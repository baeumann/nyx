#!/usr/bin/env python3
"""Build on demand, launch a Nyx example, and open it in a browser."""

import os
from pathlib import Path
import subprocess
import sys
import webbrowser


ROOT = Path(__file__).resolve().parent
EXAMPLES = (
    ("Native web app", "rust_native", "nyx-native-example"),
    ("Forum", "rust_forum", "nyx-rust-forum"),
    ("Website", "rust_site", "nyx-rust-site"),
    ("Video app", "rust_video", "nyx-rust-video"),
    ("Metrics dashboard", "rust_metrics", "nyx-metrics-example"),
)


def target_directory() -> Path:
    configured = os.environ.get("CARGO_TARGET_DIR", "target")
    target = Path(configured)
    return target if target.is_absolute() else ROOT / target


def executable_path(example: tuple) -> Path:
    name = example[2] + (".exe" if os.name == "nt" else "")
    return target_directory() / "debug" / name


def select_example():
    print("Nyx examples")
    for index, example in enumerate(EXAMPLES, start=1):
        print("  {}. {}".format(index, example[0]))
    print("  q. Quit")

    while True:
        try:
            choice = input("Choose an app [1-5, default 1]: ").strip() or "1"
        except EOFError:
            return None
        if choice.lower() == "q":
            return None
        if choice.isdigit() and 1 <= int(choice) <= len(EXAMPLES):
            return EXAMPLES[int(choice) - 1]
        print("Enter a number from 1 to {} or q.".format(len(EXAMPLES)))


def build_if_missing(executable: Path) -> bool:
    if executable.is_file():
        return True

    print("The example isn't built yet; building the project and examples now.")
    result = subprocess.run([sys.executable, str(ROOT / "build.py")], cwd=ROOT)
    if result.returncode:
        return False
    if not executable.is_file():
        print("Build finished, but the executable was not found: {}".format(executable))
        return False
    return True


def launch(executable: Path, working_directory: Path) -> int:
    process = subprocess.Popen(
        [str(executable)],
        cwd=working_directory,
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    try:
        if process.stdout is None:
            raise RuntimeError("Could not capture the app startup output.")
        for line in process.stdout:
            print(line, end="", flush=True)
            prefix = "Open in browser: "
            if line.startswith(prefix):
                url = line[len(prefix) :].strip()
                if not webbrowser.open(url):
                    print("Open this address in your browser: {}".format(url))
        return process.wait()
    except KeyboardInterrupt:
        print("\nStopping the app...")
        return 0
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main() -> int:
    example = select_example()
    if example is None:
        return 0

    executable = executable_path(example)
    if not build_if_missing(executable):
        return 1

    print("Starting {}. Press Ctrl+C to stop it.".format(example[0]), flush=True)
    return launch(executable, ROOT / "examples" / example[1])


if __name__ == "__main__":
    raise SystemExit(main())
