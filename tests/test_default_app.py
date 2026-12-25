#!/usr/bin/env python3
"""A nyx project has one app: nyx.py and build.py find it themselves when no .nyx file is named.   python tests/test_default_app.py"""
import os, socket, subprocess, sys, tempfile, time, unittest, http.client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import nyx

APP = '<application name="Tiny" version="1.0">\n<page address="/" methods="GET" title="Tiny"><content>hello from tiny</content></page>\n</application>\n'


def project(*names):
    folder = tempfile.mkdtemp(prefix="nyx-default-")
    for name in names:
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            f.write(APP)
    return folder


def run(script, folder, *args):
    return subprocess.run([sys.executable, os.path.join(ROOT, script), *args], cwd=folder, capture_output=True, text=True, timeout=60)


class FindApp(unittest.TestCase):
    def test_the_only_app_in_a_folder_is_found(self):
        folder = project("shop.nyx", "notes.txt")
        self.assertEqual(os.path.basename(nyx.find_app([folder])), "shop.nyx")

    def test_none_is_none(self):
        self.assertIsNone(nyx.find_app([project()]))

    def test_two_apps_need_a_name(self):
        with self.assertRaises(LookupError) as raised:
            nyx.find_app([project("a.nyx", "b.nyx")])
        self.assertIn("a.nyx, b.nyx", str(raised.exception))

    def test_later_folders_are_tried_when_the_first_has_none(self):
        empty, with_app = project(), project("app.nyx")
        self.assertEqual(os.path.basename(nyx.find_app([empty, with_app])), "app.nyx")

    def test_an_app_next_to_the_script_is_found_from_another_folder(self):
        # build.py and nyx.py live in the project folder; running them from elsewhere still finds the app there
        folder = project("site.nyx")
        found = nyx.find_app([project(), folder])
        self.assertTrue(found.endswith("site.nyx"))


class BuildPy(unittest.TestCase):
    def read(self, folder, *args):
        code = ("import sys; sys.path.insert(0, %r); sys.argv = ['build.py'] + %r; import build; "
                "a = build.read_arguments(); print(a.app)") % (ROOT, list(args))
        return subprocess.run([sys.executable, "-c", code], cwd=folder, capture_output=True, text=True, timeout=60)

    def test_builds_the_only_app_without_being_told(self):
        r = self.read(project("shop.nyx"))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(r.stdout.strip().endswith("shop.nyx"), r.stdout)

    def test_a_named_app_wins(self):
        r = self.read(project("a.nyx", "b.nyx"), "b.nyx")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(r.stdout.strip().endswith("b.nyx"))

    def test_no_app_is_a_clear_error(self):
        r = run("build.py", project())
        self.assertEqual(r.returncode, 1)
        self.assertIn("no .nyx file", r.stdout + r.stderr)

    def test_two_apps_are_a_clear_error(self):
        r = run("build.py", project("a.nyx", "b.nyx"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("more than one .nyx file", r.stdout + r.stderr)

    def test_help_says_the_app_is_optional(self):
        self.assertIn("[app]", run("build.py", project(), "--help").stdout)


class NyxPy(unittest.TestCase):
    def test_runs_the_only_app_without_being_told(self):
        folder = project("tiny.nyx")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "nyx.py"), "--port", str(port), "--no-tls", "--database", os.path.join(folder, "t.db")],
                                cwd=folder, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            body = None
            for _ in range(80):
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    conn.request("GET", "/")
                    body = conn.getresponse().read().decode()
                    conn.close()
                    break
                except OSError:
                    time.sleep(0.1)
            self.assertIn("hello from tiny", body or "")
        finally:
            proc.terminate()
            proc.wait(10)
            proc.stderr.close()

    def test_two_apps_are_a_clear_error(self):
        r = run("nyx.py", project("a.nyx", "b.nyx"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("more than one .nyx file", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
