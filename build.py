#!/usr/bin/env python3
"""
build.py - turn a nyx web app into ONE native program.

    python build.py                                     # builds the only .nyx file in this folder
    python build.py examples/forum.nyx                  # or say which one
    python build.py --self-signed myshop.example.com
    python build.py --certificate server.pem --private-key server.key --name forum

What you get is a single file (dist/forum, or dist/forum.exe on Windows) that contains

    * the nyx framework,
    * your web app (the pages, their code and their database setup),
    * the certificates for https,

compiled to machine code with Nuitka.  There is no .nyx file and no Python source next to it that somebody could edit,
and the program does not look for changes: what you built is what runs.  The pages are turned into Python functions
first (nyx.compile_app), so they are compiled to machine code too: the text of your pages is not in the program, and
nothing of the app is translated when the program starts.

Use "python nyx.py app.nyx" while you develop (no build, a change shows after a reload) and this script when you ship.

A native program only runs on the kind of computer it was built on.  To get Linux, macOS and Windows versions, build
on each of them (the file .github/workflows/build.yml does exactly that on GitHub).

Needs:  Python 3.8+, Nuitka (pip install nuitka), a C compiler (gcc or clang; Windows: Nuitka offers to download one),
        and on Linux the program patchelf.  Optional: openssl (only for --self-signed).
"""
import argparse
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import nyx


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Small helpers: printing and running programs
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def say(text=""):
    print(text, flush=True)


def step(number, title):
    say()
    say("[%d/6] %s" % (number, title))


def fail(text):
    say()
    say("build.py: " + text)
    sys.exit(1)


def run(command, **options):
    """Run a program and show what it prints as it goes."""
    say("      $ " + " ".join(command))
    return subprocess.run(command, **options)


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  What the person asked for
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def read_arguments():
    parser = argparse.ArgumentParser(description="Build a nyx web app into one native program.",
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="Example:  python build.py --self-signed localhost")
    parser.add_argument("app", nargs="?", help="the .nyx file to build (default: the only .nyx file in this folder, else next to build.py)")
    parser.add_argument("--name", help="name of the program (default: the name of the .nyx file)")
    parser.add_argument("--output-folder", default="dist", help="where the finished program is put (default: dist)")

    tls = parser.add_argument_group("https (certificates are built into the program)")
    tls.add_argument("--certificate", help="certificate file in PEM format (include the whole chain if you have one)")
    tls.add_argument("--private-key", help="private key file in PEM format (leave out if it is inside the certificate file)")
    tls.add_argument("--self-signed", metavar="HOST", help="make a self-signed certificate for this host name (needs openssl); "
                                                           "good for tests and internal servers, browsers will warn")
    tls.add_argument("--ca-bundle", help="trusted certificate authorities for connections the app makes to other "
                                         "servers (default: the ones of this computer)")
    tls.add_argument("--no-ca-bundle", action="store_true", help="do not build any authorities in")

    speed = parser.add_argument_group("build options")
    speed.add_argument("--lto", action="store_true", help="link time optimisation: a few percent faster, a longer build")
    speed.add_argument("--jobs", type=int, default=os.cpu_count() or 1, help="how many compiler processes to run")
    speed.add_argument("--folder", action="store_true", help="make a folder with the program and its libraries instead of one file "
                                                             "(starts faster, because nothing is unpacked)")
    speed.add_argument("--without-postgresql", action="store_true", help="leave the PostgreSQL driver out: a smaller program that "
                                                                         "builds faster and uses SQLite only")
    speed.add_argument("--no-test", action="store_true", help="do not start the finished program to check it")
    speed.add_argument("--no-compile-pages", action="store_true",
                       help="keep the text of the pages in the program and translate it at start (for finding problems)")
    speed.add_argument("--keep-build-files", action="store_true", help="keep the build folder (the C sources) for inspection")
    arguments = parser.parse_args()
    if not arguments.app:
        try:
            arguments.app = nyx.find_app()
        except LookupError as problem:
            fail(str(problem))
        if not arguments.app:
            fail("There is no .nyx file in this folder.  Say which app to build:   python build.py path/to/app.nyx")
        say("Building %s" % arguments.app)
    return arguments


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Step 1: is everything there that the build needs?
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def check_tools(arguments):
    step(1, "Checking the tools")

    if sys.version_info < (3, 8):
        fail("Python 3.8 or newer is needed.")

    try:
        import nuitka  # noqa: F401
    except ImportError:
        fail("Nuitka is not installed.  Install it with:   %s -m pip install nuitka" % sys.executable)
    say("      Nuitka: found")

    if platform.system() != "Windows":                         # on Windows Nuitka downloads its own compiler
        if not (shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")):
            fail("No C compiler found.  Install gcc or clang (Linux: apt install build-essential, macOS: xcode-select --install).")
        say("      C compiler: found")

    if platform.system() == "Linux" and not arguments.folder and not shutil.which("patchelf"):
        fail("patchelf is needed to build one single file on Linux.  Install it:   apt install patchelf   (or: pip install patchelf)")

    if arguments.self_signed and not shutil.which("openssl"):
        fail("--self-signed needs the openssl program.  Install it, or pass --certificate and --private-key instead.")


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Step 2: is the app itself fine?  (Better to learn about a typo now than after twenty minutes of compiling.)
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def check_app(arguments):
    step(2, "Reading the app")

    if not os.path.isfile(arguments.app):
        fail("There is no file %s" % arguments.app)

    with open(arguments.app, encoding="utf-8") as handle:
        text = handle.read()

    try:
        app = nyx.parse_app(text, arguments.app)
    except nyx.TemplateError as problem:
        fail("The app has an error:\n      %s" % problem)

    say("      %s %s: %d pages and actions, %d layouts, %d partials, %d background jobs, %d tables" % (
        app.name, app.version, len(app.routes), len(app.layouts), len(app.partials), len(app.jobs), len(app.tables)))
    return app


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Step 3: the certificates that get built into the program
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def make_self_signed_certificate(host, folder):
    """Ask openssl for a certificate that is valid for `host` (and for localhost, for testing)."""
    certificate, key = os.path.join(folder, "certificate.pem"), os.path.join(folder, "private_key.pem")
    names = ["DNS:" + host] + (["DNS:localhost"] if host != "localhost" else []) + ["IP:127.0.0.1"]
    result = run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "825",
                  "-subj", "/CN=" + host, "-addext", "subjectAltName=" + ",".join(names),
                  "-keyout", key, "-out", certificate], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        fail("openssl could not make the certificate:\n" + result.stderr.decode(errors="replace"))
    return certificate, key


def find_ca_bundle(arguments):
    """The list of trusted certificate authorities: the one asked for, or the one of this computer."""
    if arguments.no_ca_bundle:
        return None
    if arguments.ca_bundle:
        return arguments.ca_bundle

    candidates = [ssl.get_default_verify_paths().cafile]
    try:
        import certifi
        candidates.append(certifi.where())
    except ImportError:
        pass
    candidates += ["/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem"]

    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def collect_tls_files(arguments, app, work_folder):
    step(3, "Collecting the certificates")

    certificate, key = arguments.certificate, arguments.private_key

    if arguments.self_signed:
        certificate, key = make_self_signed_certificate(arguments.self_signed, work_folder)
        say("      made a self-signed certificate for %s" % arguments.self_signed)

    # the app file may name its certificate itself (<setting name="tls_certificate_file" ...>)
    app_folder = os.path.dirname(os.path.abspath(arguments.app))
    if not certificate and app.settings.get("tls_certificate_file"):
        certificate = os.path.join(app_folder, app.settings["tls_certificate_file"])
        if app.settings.get("tls_private_key_file"):
            key = os.path.join(app_folder, app.settings["tls_private_key_file"])

    if certificate:
        for path in (certificate, key):
            if path and not os.path.isfile(path):
                fail("The file %s does not exist." % path)
        try:                                                   # the same check the program will do at start
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate, key)
        except (ssl.SSLError, OSError) as problem:
            fail("The certificate and key do not fit together: %s" % problem)
        say("      https: the certificate %s is built in; the program serves https by itself" % os.path.basename(certificate))
    else:
        say("      no certificate given: the program serves plain http (run it behind a proxy, or build again with --certificate)")

    ca_bundle = find_ca_bundle(arguments)
    if ca_bundle:
        say("      trusted authorities: built in from %s" % ca_bundle)

    return certificate, key, ca_bundle


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Step 4: nyx + app + certificates become one Python file
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def write_bundle(arguments, name, certificate, key, ca_bundle, work_folder):
    step(4, "Putting framework, app and certificates into one file")

    app_text, with_pages = None, False
    if not arguments.no_compile_pages:
        try:
            app_text, pages_source, report = nyx.compile_app(arguments.app)
        except nyx.TemplateError as problem:
            fail(str(problem))
        done = [line for line in report if line.startswith("compiled")]
        say("      pages compiled ahead of time: %d of %d" % (len(done), len(report)))
        for line in report:
            if not line.startswith("compiled"):
                say("      " + line)                           # a piece that has to be translated at start
        with open(os.path.join(work_folder, "nyx_pages.py"), "w", encoding="utf-8") as handle:
            handle.write(pages_source)
        with_pages = True

    bundle_text = nyx.make_bundle(arguments.app, certificate, key, ca_bundle, app_text=app_text, with_pages=with_pages)
    bundle_path = os.path.join(work_folder, name + ".py")

    with open(bundle_path, "w", encoding="utf-8") as handle:
        handle.write(bundle_text)

    say("      %s (%d KB, the app and the certificates are stored compressed)" % (bundle_path, len(bundle_text) // 1024))
    return bundle_path


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Step 5: Nuitka compiles it to machine code
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def optional_packages():
    """Packages that are used only if they are installed: the PostgreSQL driver."""
    found = []
    for package in ("psycopg", "psycopg_binary", "psycopg2"):
        try:
            __import__(package)
            found.append(package)
        except ImportError:
            pass
    return found


def compile_program(arguments, name, bundle_path, work_folder):
    step(5, "Compiling with Nuitka (this takes a few minutes; the next builds are faster)")

    command = [sys.executable, "-m", "nuitka",
               "--standalone" if arguments.folder else "--onefile",
               "--output-dir=" + work_folder,
               "--output-filename=" + name,
               "--jobs=%d" % arguments.jobs,
               "--assume-yes-for-downloads",                    # nobody is there to answer questions in a build
               "--python-flag=no_docstrings",                   # smaller and no help texts to read
               "--python-flag=-O",
               "--lto=yes" if arguments.lto else "--lto=no",
               "--no-progressbar" if not sys.stdout.isatty() else "--show-progress"]

    for package in ([] if arguments.without_postgresql else optional_packages()):
        command.append("--include-package=" + package)
        say("      including the database driver %s" % package)

    if platform.system() == "Windows":
        command.append("--windows-console-mode=force")           # a server prints to its console

    command.append(bundle_path)

    started = time.time()
    result = run(command)
    if result.returncode != 0:
        fail("Nuitka stopped with an error (see above).")
    say("      compiled in %d seconds" % (time.time() - started))

    return find_result(arguments, name, work_folder)


def find_result(arguments, name, work_folder):
    """Where Nuitka put the program (a file, or with --folder a .dist folder)."""
    if arguments.folder:
        for entry in os.listdir(work_folder):
            if entry.endswith(".dist"):
                return os.path.join(work_folder, entry)
        fail("Nuitka did not make a .dist folder in %s" % work_folder)

    path = os.path.join(work_folder, name + (".exe" if platform.system() == "Windows" else ""))
    if not os.path.isfile(path):
        fail("Nuitka did not make %s" % path)
    return path


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
#  Step 6: put it where it belongs and try it
# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def first_certificate_in(path):
    """The first certificate of a PEM file, as the bytes a server sends."""
    with open(path, encoding="ascii", errors="ignore") as handle:
        text = handle.read()
    start = text.index("-----BEGIN CERTIFICATE-----")
    end = text.index("-----END CERTIFICATE-----", start) + len("-----END CERTIFICATE-----")
    return ssl.PEM_cert_to_DER_cert(text[start:end])


def serves_built_in_certificate(port, certificate):
    """True if the program answers TLS with exactly the certificate that was built in."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", port), timeout=5) as plain:
        with context.wrap_socket(plain) as secure:
            return secure.getpeercert(binary_form=True) == first_certificate_in(certificate)


def try_program(program, name, certificate):
    """Start the finished program, ask it for its front page (over https when a certificate is built in), stop it."""
    port = free_port()
    folder = tempfile.mkdtemp(prefix="nyx-try-")
    if os.path.isdir(program):
        program = os.path.join(program, name + (".exe" if platform.system() == "Windows" else ""))
    process = subprocess.Popen([program, "--port", str(port)], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    scheme = "https" if certificate else "http"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT) if certificate else None
    if context:
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE    # the certificate itself is compared below

    try:
        for _ in range(150):                                   # a one-file program unpacks itself first: be patient
            if process.poll() is not None:
                return False, "the program stopped at once:\n" + process.stdout.read().decode(errors="replace")
            try:
                url = "%s://127.0.0.1:%d/" % (scheme, port)
                try:
                    status = urllib.request.urlopen(url, timeout=3, context=context).status
                except urllib.error.HTTPError as problem:      # an app without a front page still proves that it runs
                    status = problem.code
                if status >= 500:
                    return False, "%s answered %d" % (url, status)
                if certificate and not serves_built_in_certificate(port, certificate):
                    return False, "the program does not serve the certificate that was built in"
                return True, "%s answered %d%s" % (url, status, " with the built-in certificate" if certificate else "")
            except (OSError, ssl.SSLError):
                time.sleep(0.2)
        return False, "the program did not answer within 30 seconds"
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        shutil.rmtree(folder, ignore_errors=True)


def finish(arguments, name, built, certificate, work_folder):
    step(6, "Finishing")

    os.makedirs(arguments.output_folder, exist_ok=True)
    target = os.path.join(arguments.output_folder, os.path.basename(built))
    if os.path.isdir(target):
        shutil.rmtree(target)
    if os.path.isdir(built):
        shutil.copytree(built, target)
    else:
        shutil.copy2(built, target)
    target = os.path.abspath(target)

    if not arguments.no_test:
        worked, message = try_program(target, name, certificate)
        say("      test run: %s" % message)
        if not worked:
            say("      The program was built, but the test run failed.  Start it by hand to see why:  %s" % target)
            sys.exit(1)

    if not arguments.keep_build_files:
        shutil.rmtree(work_folder, ignore_errors=True)

    size = os.path.getsize(target) if os.path.isfile(target) else sum(
        os.path.getsize(os.path.join(root, f)) for root, _, files in os.walk(target) for f in files)

    say()
    say("Done: %s  (%.1f MB)" % (target, size / 1e6))
    say()
    say("Run it:        %s" % target)
    say("Other port:    %s --port 443       (all the nyx options work: --host, --workers, --db, --log ...)" % target)
    if certificate:
        say("https is built in.  Behind a proxy that already does https, add --no-tls.")


# ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def main():
    arguments = read_arguments()
    name = arguments.name or os.path.splitext(os.path.basename(arguments.app))[0]

    check_tools(arguments)
    app = check_app(arguments)

    work_folder = tempfile.mkdtemp(prefix="nyx-build-")
    certificate, key, ca_bundle = collect_tls_files(arguments, app, work_folder)
    bundle_path = write_bundle(arguments, name, certificate, key, ca_bundle, work_folder)
    built = compile_program(arguments, name, bundle_path, work_folder)
    finish(arguments, name, built, certificate, work_folder)


if __name__ == "__main__":
    main()
