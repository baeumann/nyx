#!/usr/bin/env python3
"""get_nyx.py: the lock file, the download (from a local folder that stands in for GitHub), pins, versions, self-update.
python tests/test_get_nyx.py"""
import hashlib, os, pathlib, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "get_nyx.py")
with open(TOOL, encoding="utf-8") as _f:
    TOOL_TEXT = _f.read()

NYX_OLD = '__version__ = "3.1.0"\nprint("old")\n'
NYX_NEW = '__version__ = "3.2.0"\nprint("new")\n'
BUILD = "print('build')\n"


class GetNyx(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="raw-")               # stands in for raw.githubusercontent.com
        self.project = tempfile.mkdtemp(prefix="project-")        # a project: the tool and (later) its lock
        shutil.copy(TOOL, os.path.join(self.project, "get_nyx.py"))
        self.lock("repo = me/nyx\nref = main\nmin_version = 3.2.0\n")
        self.publish("main", NYX_NEW)

    def lock(self, text):
        with open(os.path.join(self.project, "nyx.lock"), "w", encoding="utf-8") as f:
            f.write(text)

    def publish(self, ref, nyx_text, tool_text=None):
        folder = os.path.join(self.base, "me", "nyx", ref)
        os.makedirs(folder, exist_ok=True)
        for name, text in (("nyx.py", nyx_text), ("build.py", BUILD), ("get_nyx.py", tool_text or TOOL_TEXT)):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write(text)

    def run_tool(self, *args, **env):
        environment = dict(os.environ, NYX_RAW_BASE=pathlib.Path(self.base).as_uri(), **env)
        environment.pop("NYX_TOKEN", None)
        return subprocess.run([sys.executable, os.path.join(self.project, "get_nyx.py"), *args], capture_output=True, text=True,
                              env=environment, timeout=60)

    def read(self, name):
        with open(os.path.join(self.project, name), encoding="utf-8") as f:
            return f.read()

    def test_downloads_the_files(self):
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read("nyx.py"), NYX_NEW)
        self.assertEqual(self.read("build.py"), BUILD)

    def test_every_run_downloads_again(self):
        self.run_tool()
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("downloaded again, unchanged"), 3, r.stdout)
        with open(os.path.join(self.project, "nyx.py"), "a", encoding="utf-8") as f:     # a file edited by hand is replaced
            f.write("# edited\n")
        self.run_tool()
        self.assertEqual(self.read("nyx.py"), NYX_NEW)

    def test_a_newer_version_upstream_is_picked_up(self):
        self.run_tool()
        self.publish("main", NYX_NEW.replace("3.2.0", "3.3.0") + "# newer\n")
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nyx.py: updated 3.2.0 -> 3.3.0", r.stdout)
        self.assertIn("# newer", self.read("nyx.py"))

    def test_the_script_updates_itself(self):
        self.run_tool()
        self.publish("main", NYX_NEW, TOOL_TEXT + "\n# a newer get_nyx\n")
        r = self.run_tool()
        self.assertIn("get_nyx.py: updated", r.stdout)
        self.assertIn("# a newer get_nyx", self.read("get_nyx.py"))
        self.assertEqual(self.run_tool().returncode, 0)               # and the new one still works

    def test_a_failed_download_changes_nothing(self):
        self.run_tool()
        os.remove(os.path.join(self.base, "me", "nyx", "main", "get_nyx.py"))      # the last file is missing upstream
        self.publish("main", NYX_NEW.replace("3.2.0", "3.9.0"))
        os.remove(os.path.join(self.base, "me", "nyx", "main", "get_nyx.py"))
        r = self.run_tool()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not download", r.stderr)
        self.assertEqual(self.read("nyx.py"), NYX_NEW)               # nothing was replaced

    def test_without_a_connection_it_fails_and_keeps_the_files(self):
        self.run_tool()
        shutil.rmtree(os.path.join(self.base, "me"))
        r = self.run_tool()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.read("nyx.py"), NYX_NEW)

    def test_the_first_run_creates_the_lock(self):
        os.remove(os.path.join(self.project, "nyx.lock"))
        os.makedirs(os.path.join(self.base, "baeumann"))
        shutil.copytree(os.path.join(self.base, "me", "nyx"), os.path.join(self.base, "baeumann", "nyx"))     # the default repository
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nyx.lock written", r.stdout)
        self.assertIn("repo = baeumann/nyx", self.read("nyx.lock"))

    def test_refuses_a_nyx_that_is_too_old(self):
        self.publish("main", NYX_OLD)
        r = self.run_tool()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("older than 3.2.0", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.project, "nyx.py")))

    def test_pin_writes_hashes_and_checks_them(self):
        ref = "a" * 40
        self.publish(ref, NYX_NEW)
        r = self.run_tool("--pin", "--ref", ref)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lock = self.read("nyx.lock")
        self.assertIn("ref = " + ref, lock)
        self.assertIn("sha256:nyx.py = " + hashlib.sha256(NYX_NEW.encode()).hexdigest(), lock)
        self.assertIn("min_version = 3.2.0", lock)
        self.assertEqual(self.run_tool("--check").returncode, 0)
        with open(os.path.join(self.project, "nyx.py"), "a", encoding="utf-8") as f:     # somebody edits the downloaded file
            f.write("# edited\n")
        r = self.run_tool("--check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nyx.py does not match nyx.lock", r.stdout)
        r = self.run_tool()                                       # a plain run repairs it from the pinned commit
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read("nyx.py"), NYX_NEW)

    def test_a_download_that_does_not_match_the_pin_is_rejected(self):
        ref = "b" * 40
        self.publish(ref, NYX_NEW)
        self.run_tool("--pin", "--ref", ref)
        os.remove(os.path.join(self.project, "nyx.py"))
        self.publish(ref, NYX_NEW + "# tampered\n")
        r = self.run_tool()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("does not match the hash", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.project, "nyx.py")))

    def test_missing_file_is_a_clear_error(self):
        os.remove(os.path.join(self.base, "me", "nyx", "main", "build.py"))
        r = self.run_tool()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not download", r.stderr)

    def test_it_does_nothing_inside_the_nyx_repository(self):
        os.makedirs(os.path.join(self.project, "tests"))
        open(os.path.join(self.project, "tests", "test_app_format.py"), "w").close()
        r = self.run_tool()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nyx repository itself", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
