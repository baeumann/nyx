#!/usr/bin/env python3
"""
benchmark.py - how fast is your app as a native program, and how fast with plain Python?  Measure it on YOUR computer.

    python benchmark.py examples/forum.nyx --build                 # builds the native program first (a few minutes)
    python benchmark.py examples/forum.nyx --native dist/forum     # you built it already
    python benchmark.py examples/forum.nyx --native-only dist/forum --paths / /about

What it does:

    1. starts your app twice, side by side: once with "python nyx.py app.nyx", once as the native program,
       each with its own empty database in a temporary folder (your own database is never touched);
    2. for the forum example it fills the database with a few posts and comments, so the pages have something to show;
    3. sends requests to every address from several connections for a few seconds, one program after the other,
       and does that several times in turns, so that a slow moment of the computer hits both the same;
    4. prints requests per second (best and median) and how long a request took (median and 99th percentile).

Everything is plain http on 127.0.0.1 (--no-tls) so that both programs do the same work.

Read the numbers with care:

    * The load generator is Python too and runs on the same computer.  With few cores it is part of what you measure.
      Use --load-processes 2 (or more) on a computer with many cores, and close other programs.
    * Run it more than once.  A laptop on battery or a busy computer gives different results every time.
    * The native program is NOT always faster.  It runs on the libpython that Nuitka ships; a Python that was built
      with all optimisations (profile-guided, BOLT, link-time) can be faster than that.  That is exactly why this
      script exists: the answer depends on your computer.

Only the Python standard library is used.  Nuitka is needed only with --build.
"""
import argparse
import asyncio
import concurrent.futures
import http.client
import json
import os
import platform
import re
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import sysconfig
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  The command line
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def read_arguments():
    parser = argparse.ArgumentParser(description="Compare a nyx app run with Python and as a native program.")
    parser.add_argument("app", nargs="?", help=".nyx file (default: the only .nyx file here, else examples/forum.nyx)")

    what = parser.add_argument_group("what to compare")
    what.add_argument("--native", metavar="PROGRAM", help="the native program that build.py made (default: dist/<app name>)")
    what.add_argument("--build", action="store_true", help="build the native program first with build.py (takes minutes)")
    what.add_argument("--jobs", type=int, default=2, help="with --build: C compiler processes (default 2)")
    what.add_argument("--python-only", action="store_true", help="measure only the Python run")
    what.add_argument("--native-only", action="store_true", help="measure only the native program")
    what.add_argument("--runner", default=sys.executable, metavar="COMMAND",
                      help="how to start the Python run (default: this Python; for example: 'python3.12' or 'nython')")

    load = parser.add_argument_group("the load")
    load.add_argument("--paths", nargs="+", metavar="ADDRESS", help="addresses to request (default: / ; the forum example: several)")
    load.add_argument("--seconds", type=float, default=5, help="seconds per address and run (default 5)")
    load.add_argument("--runs", type=int, default=3, help="how many times to repeat everything, in turns (default 3)")
    load.add_argument("--connections", type=int, default=16, help="simultaneous connections per load process (default 16)")
    load.add_argument("--load-processes", type=int, default=1, help="processes that send requests (default 1)")
    load.add_argument("--warmup", type=float, default=1.0, help="seconds of warm-up before measuring (default 1)")

    server = parser.add_argument_group("how the app is started (the same for both)")
    server.add_argument("--threads", type=int, default=0, help="nyx --threads (default 0: pages run on the event loop, fastest)")
    server.add_argument("--workers", type=int, default=1, help="nyx --workers (default 1)")
    server.add_argument("--seed", choices=["auto", "forum", "none"], default="auto",
                        help="fill the database first (default auto: only for forum.nyx)")
    parser.add_argument("--json", metavar="FILE", help="also write the results to this file")
    return parser.parse_args()


def say(text=""):
    print(text, flush=True)


def fail(text):
    print("benchmark.py: " + text, file=sys.stderr)
    sys.exit(2)


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Starting and stopping the programs
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class Program:
    """One program to measure: a name, the command that starts it, and the folder it runs in."""

    def __init__(self, name, command, folder):
        self.name, self.command, self.folder = name, command, folder
        self.port, self.process, self.results = None, None, {}

    def start(self, arguments):
        os.makedirs(self.folder, exist_ok=True)
        self.port = free_port()
        command = self.command + ["--host", "127.0.0.1", "--port", str(self.port), "--no-tls",
                                  "--threads", str(arguments.threads), "--workers", str(arguments.workers),
                                  "--database", os.path.join(self.folder, "benchmark.db")]
        self.log = open(os.path.join(self.folder, "log.txt"), "w", encoding="utf-8")
        env = dict(os.environ, NYX_SECRET="benchmark")
        self.process = subprocess.Popen(command, cwd=self.folder, stdout=self.log, stderr=subprocess.STDOUT, env=env)
        self.wait_until_ready()

    def wait_until_ready(self):
        deadline = time.time() + 60                             # the first start of a native program unpacks itself
        while time.time() < deadline:
            if self.process.poll() is not None:
                fail("%s stopped right after the start:\n%s" % (self.name, self.read_log()))
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.1)
        fail("%s did not start within a minute:\n%s" % (self.name, self.read_log()))

    def read_log(self):
        self.log.flush()
        with open(os.path.join(self.folder, "log.txt"), encoding="utf-8") as handle:
            return handle.read()[-2000:]

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
        if getattr(self, "log", None):
            self.log.close()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Something to show: a few posts and comments for the forum example
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def seed_forum(port):
    cookie = None

    def call(method, path, fields=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if fields else {}
        if cookie:
            headers["Cookie"] = cookie
        connection.request(method, path, urllib.parse.urlencode(fields) if fields else None, headers)
        response = connection.getresponse()
        response.read()
        return response

    cookie = call("POST", "/register", {"username": "bench", "password": "benchmark-password"}).getheader("Set-Cookie", "").split(";")[0]
    if not cookie:
        fail("could not create the test account in the forum example")
    for number in range(1, 41):
        call("POST", "/b/general", {"title": "A post about topic number %d" % number, "body": "Some text & more <text> %d" % number})
    for number in range(1, 31):
        call("POST", "/b/general/1", {"body": "Comment number %d, with a few words in it." % number})


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  The load generator (runs in its own processes)
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def generate_load(port, path, seconds, connections):
    """Send requests on `connections` keep-alive connections for `seconds` -> (requests, errors, [milliseconds each])."""
    return asyncio.run(_load(port, path, seconds, connections))


async def _load(port, path, seconds, connections):
    request = ("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: keep-alive\r\n\r\n" % (path, port)).encode()
    stop = time.perf_counter() + seconds
    done = [0, 0]
    times = []

    async def one_connection():
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        while time.perf_counter() < stop:
            started = time.perf_counter()
            writer.write(request)
            head = await reader.readuntil(b"\r\n\r\n")
            length = int(re.search(rb"content-length:\s*(\d+)", head, re.I).group(1))
            await reader.readexactly(length)
            times.append((time.perf_counter() - started) * 1000)
            done[0] += 1
            if not head.startswith(b"HTTP/1.1 200"):
                done[1] += 1
        writer.close()

    await asyncio.gather(*(one_connection() for _ in range(connections)))
    return done[0], done[1], times


def measure(pool, arguments, port, path, seconds):
    """One measurement of one address -> (requests per second, errors, latencies in ms)."""
    started = time.perf_counter()
    jobs = [pool.submit(generate_load, port, path, seconds, arguments.connections) for _ in range(arguments.load_processes)]
    count, errors, times = 0, 0, []
    for job in jobs:
        c, e, t = job.result()
        count, errors, times = count + c, errors + e, times + t
    elapsed = max(time.perf_counter() - started, 0.001)
    return count / min(elapsed, seconds + 0.5), errors, times


def percentile(values, share):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))]


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Finding or building the native program
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def find_app(arguments):
    if arguments.app:
        return arguments.app
    here = [name for name in sorted(os.listdir(".")) if name.endswith(".nyx")]
    if len(here) == 1:
        return here[0]
    return os.path.join(HERE, "examples", "forum.nyx")


def native_program(arguments, app, work):
    if arguments.python_only:
        return None
    if arguments.build:
        say("Building the native program (this takes a few minutes) ...")
        folder = os.path.join(work, "dist")
        command = [sys.executable, os.path.join(HERE, "build.py"), app, "--no-test", "--jobs", str(arguments.jobs),
                   "--output-folder", folder, "--name", "benchmark_native"]
        if subprocess.run(command).returncode != 0:
            fail("the build failed (see above)")
        return os.path.join(folder, "benchmark_native" + (".exe" if platform.system() == "Windows" else ""))
    wanted = arguments.native
    if not wanted:
        stem = os.path.splitext(os.path.basename(app))[0]
        for folder in (os.getcwd(), HERE):
            for name in (stem, stem + ".exe"):
                if os.path.isfile(os.path.join(folder, "dist", name)):
                    wanted = os.path.join(folder, "dist", name)
                    break
    if not wanted:
        fail("no native program found. Build one with   python build.py %s   and pass it with --native, or use --build "
             "(or --python-only to measure only Python)." % app)
    if not os.path.isfile(wanted):
        fail("the native program %s does not exist" % wanted)
    return os.path.abspath(wanted)


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  The report
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def describe_computer(arguments, native):
    optimised = "--enable-optimizations" in (sysconfig.get_config_var("CONFIG_ARGS") or "")
    say("Computer:  %s, %s, %d cores" % (platform.platform(), platform.machine(), os.cpu_count() or 1))
    say("Python:    %s%s" % (platform.python_version(), "  (built with --enable-optimizations)" if optimised else ""))
    if native:
        say("Native:    %s  (%.1f MB)" % (native, os.path.getsize(native) / 1e6))
    say("Load:      %d process(es) x %d connections, %.0f s per address, %d runs in turns (plain http, %d threads, %d worker)" % (
        arguments.load_processes, arguments.connections, arguments.seconds, arguments.runs, arguments.threads, arguments.workers))
    say()


def report(programs, paths):
    say()
    say("Requests per second (higher is better); the middle value of the runs, the best in brackets.  ms = how long one request took.")
    say()
    names = [p.name for p in programs]
    header = "%-26s" % "address"
    for name in names:
        header += "  %-24s %-14s" % (name, "ms median/p99")
    if len(programs) == 2:
        header += "  %s" % ("%s / %s" % (names[1], names[0]))
    say(header)
    say("-" * len(header))
    summary = {}
    for path in paths:
        line = "%-26s" % path[:26]
        middles = []
        for program in programs:
            runs, errors, times = program.results[path]
            middle, best = statistics.median(runs), max(runs)
            middles.append(middle)
            line += "  %-24s %-14s" % ("%7d  (%d)" % (middle, best), "%.2f / %.2f" % (percentile(times, 0.5), percentile(times, 0.99)))
            summary.setdefault(program.name, {})[path] = {"requests_per_second_median": middle, "requests_per_second_best": best,
                                                          "ms_median": percentile(times, 0.5), "ms_p99": percentile(times, 0.99),
                                                          "errors": errors}
            if errors:
                line += " (%d errors!)" % errors
        if len(programs) == 2 and middles[0]:
            line += "  %+.0f%%" % ((middles[1] / middles[0] - 1) * 100)
        say(line)
    if len(programs) == 2:
        say()
        say("The last column: how much faster (+) or slower (-) the second program is than the first.")
    return summary


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Main
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def main():
    arguments = read_arguments()
    app = os.path.abspath(find_app(arguments))
    if not os.path.isfile(app):
        fail("the app file %s does not exist" % app)
    work = tempfile.mkdtemp(prefix="nyx-benchmark-")
    programs = []
    try:
        native = native_program(arguments, app, work)
        copy = os.path.join(work, "app", os.path.basename(app))
        os.makedirs(os.path.dirname(copy))
        shutil.copy(app, copy)

        if not arguments.native_only:
            python_command = shlex.split(arguments.runner, posix=os.name != "nt") + [os.path.join(HERE, "nyx.py"), copy]
            programs.append(Program("python nyx.py", python_command, os.path.join(work, "python")))
        if native:
            programs.append(Program("native program", [native], os.path.join(work, "native")))

        seed = arguments.seed == "forum" or (arguments.seed == "auto" and os.path.basename(app) == "forum.nyx")
        paths = arguments.paths or (["/", "/login", "/b/general", "/b/general/1"] if seed else ["/"])

        describe_computer(arguments, native)
        for program in programs:
            program.start(arguments)
            if seed:
                seed_forum(program.port)
            program.results = {path: ([], 0, []) for path in paths}

        with concurrent.futures.ProcessPoolExecutor(max_workers=arguments.load_processes) as pool:
            for path in paths:
                for program in programs:                        # warm up: caches, imports, the first connections
                    measure(pool, arguments, program.port, path, arguments.warmup)
            for number in range(1, arguments.runs + 1):
                say("run %d of %d ..." % (number, arguments.runs))
                for path in paths:
                    for program in programs:
                        rate, errors, times = measure(pool, arguments, program.port, path, arguments.seconds)
                        runs, total_errors, all_times = program.results[path]
                        runs.append(rate)
                        program.results[path] = (runs, total_errors + errors, all_times + times)
        summary = report(programs, paths)
        if arguments.json:
            with open(arguments.json, "w", encoding="utf-8") as handle:
                json.dump({"python": platform.python_version(), "cores": os.cpu_count(), "results": summary}, handle, indent=2)
            say("\nresults written to %s" % arguments.json)
    finally:
        for program in programs:
            program.stop()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
