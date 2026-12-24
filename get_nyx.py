#!/usr/bin/env python3
"""Fetch nyx.py, build.py and this script from the nyx repository.   python get_nyx.py [--pin] [--ref REF] [--check]

A nyx project does not keep a copy of the framework.  Put this one file in the project folder (next to your .nyx file)
and run it: it downloads the files named in nyx.lock, every time, and replaces what is there.  Download it once with

    python -c "import urllib.request as u; u.urlretrieve('https://raw.githubusercontent.com/baeumann/nyx/main/get_nyx.py', 'get_nyx.py')"

and from then on `python get_nyx.py` also updates this script itself.  nyx.lock (created on the first run) says which
repository and branch, tag or commit to take; the downloaded files belong in .gitignore (not get_nyx.py and nyx.lock).

    python get_nyx.py            download the files again
    python get_nyx.py --pin      pin the commit and the hash of each file in nyx.lock (a pinned file that does not match is refused)
    python get_nyx.py --ref v3   use this branch, tag or commit from now on (written to nyx.lock)
    python get_nyx.py --check    are the files there, and do they match the pins?  (no network)

Only the standard library is used.  For a private repository set NYX_TOKEN to a token that may read it; it is sent to
raw.githubusercontent.com and nowhere else.  (GITHUB_TOKEN is deliberately not used: a token of another account makes
GitHub answer "404" even for a public repository.)"""
import argparse, hashlib, os, re, shutil, subprocess, sys, tempfile, urllib.error, urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
LOCK = os.path.join(ROOT, "nyx.lock")
FILES = ("nyx.py", "build.py", "get_nyx.py")                # this script last: it replaces itself when everything else worked
RAW = os.environ.get("NYX_RAW_BASE", "https://raw.githubusercontent.com")      # a file:// folder works too (the tests use it)
DEFAULT_LOCK = {"repo": "baeumann/nyx", "ref": "main"}


def read_lock():
    values = {}
    if os.path.isfile(LOCK):
        with open(LOCK, encoding="utf-8") as handle:
            for line in handle:
                line = line.split("#", 1)[0].strip()
                if "=" in line:
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip()
    for key, value in DEFAULT_LOCK.items():
        values.setdefault(key, value)
    return values


def write_lock(values):
    head = ["# Which nyx this project runs on.  get_nyx.py downloads nyx.py, build.py and itself from https://github.com/<repo>.",
            "# repo / ref: where from (ref = branch, tag or commit).  min_version: refuse an older nyx.py.",
            "# sha256:<file>: written by  python get_nyx.py --pin  (a file that does not match is refused).", ""]
    lines = head + ["%s = %s" % (key, values[key]) for key in ("repo", "ref", "min_version") if values.get(key)]
    lines += ["sha256:%s = %s" % (name, values["sha256:" + name]) for name in FILES if values.get("sha256:" + name)]
    with open(LOCK, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")


def version_of(text):
    found = re.search(r'^__version__\s*=\s*"([0-9.]+)"', text, re.M)
    return tuple(int(part) for part in found.group(1).split(".")) if found else ()


def shown(version):
    return ".".join(str(part) for part in version) or "?"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def download(repo, ref, name):
    url = "%s/%s/%s/%s" % (RAW, repo, ref, name)
    request = urllib.request.Request(url, headers={"User-Agent": "get_nyx"})
    token = os.environ.get("NYX_TOKEN")
    if token and url.startswith("https://raw.githubusercontent.com/"):
        request.add_header("Authorization", "token " + token)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as problem:
        hint = " (a private repository needs NYX_TOKEN)" if problem.code == 404 else ""
        sys.exit("could not download %s: HTTP %s%s" % (url, problem.code, hint))
    except (urllib.error.URLError, OSError) as problem:
        sys.exit("could not download %s: %s" % (url, problem))


def resolve_commit(repo, ref):
    """The commit a branch or tag points to, so that --pin can name it.  Needs git; a full commit id is used as it is."""
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return ref
    if not shutil.which("git"):
        sys.exit("--pin needs git to find the commit of '%s'; or put the commit id in nyx.lock yourself" % ref)
    for pattern in (ref, "refs/heads/" + ref, "refs/tags/" + ref + "^{}", "refs/tags/" + ref):
        run = subprocess.run(["git", "ls-remote", "https://github.com/%s.git" % repo, pattern], capture_output=True, text=True, timeout=60)
        for line in run.stdout.splitlines():
            commit, name = line.split("\t")
            if name in ("refs/heads/" + ref, "refs/tags/" + ref + "^{}", "refs/tags/" + ref):
                return commit
    sys.exit("could not find '%s' in %s" % (ref, repo))


def check(name, data, values):
    """Refuse a download that does not match its pin, or a nyx.py older than min_version."""
    pinned = values.get("sha256:" + name)
    if pinned and digest(data) != pinned:
        sys.exit("%s from %s@%s does not match the hash in nyx.lock (got %s)" % (name, values["repo"], values["ref"], digest(data)))
    if name == "nyx.py" and values.get("min_version"):
        wanted = tuple(int(part) for part in values["min_version"].split("."))
        if version_of(data.decode("utf-8", "replace")) < wanted:
            sys.exit("nyx.py from %s@%s is older than %s (nyx.lock min_version).  Publish the newer nyx first, or change ref." % (
                values["repo"], values["ref"], values["min_version"]))


def install(name, data):
    handle, temporary = tempfile.mkstemp(dir=ROOT, prefix=name + ".")
    with os.fdopen(handle, "wb") as out:
        out.write(data)
    os.replace(temporary, os.path.join(ROOT, name))


def status():
    """Which files are present, and do they match the pinned hashes?  No network."""
    values, problems = read_lock(), []
    for name in FILES:
        path = os.path.join(ROOT, name)
        if not os.path.isfile(path):
            problems.append("%s is missing" % name)
        elif values.get("sha256:" + name):
            with open(path, "rb") as handle:
                if digest(handle.read()) != values["sha256:" + name]:
                    problems.append("%s does not match nyx.lock" % name)
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description="Download nyx.py, build.py and this script from the nyx repository (see nyx.lock).")
    parser.add_argument("--pin", action="store_true", help="pin ref to its commit and write the hash of each file into nyx.lock")
    parser.add_argument("--ref", help="use this branch, tag or commit instead of the one in nyx.lock (written to nyx.lock)")
    parser.add_argument("--check", action="store_true", help="only check that the files are there and match the pins (no network)")
    args = parser.parse_args(argv)

    if os.path.isfile(os.path.join(ROOT, "tests", "test_app_format.py")):
        sys.exit("this is the nyx repository itself: there is nothing to download here")
    values = read_lock()
    if args.check:
        problems = status()
        print("\n".join(problems) if problems else "nyx files ok")
        return 1 if problems else 0
    if args.ref:
        values["ref"] = args.ref
    if args.pin:
        values["ref"] = resolve_commit(values["repo"], values["ref"])
        for name in FILES:
            values.pop("sha256:" + name, None)

    # download everything first, check it, and only then replace files: a failure leaves the project as it was
    fetched = {}
    for name in FILES:
        data = download(values["repo"], values["ref"], name)
        if args.pin:
            values["sha256:" + name] = digest(data)
        check(name, data, values)
        fetched[name] = data
    where = "%s@%s" % (values["repo"], values["ref"][:12])
    for name in FILES:
        path = os.path.join(ROOT, name)
        local = None
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                local = handle.read()
        data = fetched[name]
        if local != data:
            install(name, data)
        if local is None:
            print("%s: downloaded from %s (%d bytes)" % (name, where, len(data)))
        elif local == data:
            print("%s: downloaded again, unchanged (%s)" % (name, where))
        elif name == "nyx.py":
            print("%s: updated %s -> %s (%s)" % (name, shown(version_of(local.decode("utf-8", "replace"))),
                                                shown(version_of(data.decode("utf-8", "replace"))), where))
        else:
            print("%s: updated (%s)" % (name, where))
    if args.pin or args.ref or not os.path.isfile(LOCK):
        write_lock(values)
        print("nyx.lock written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
