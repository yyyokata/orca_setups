import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "sync-from-local.py"
spec = importlib.util.spec_from_file_location("sync_from_local", SCRIPT)
mod = importlib.util.module_from_spec(spec)
sys.modules["sync_from_local"] = mod
spec.loader.exec_module(mod)


class SyncFromLocalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "docs").mkdir()
        shutil.copy2(REPO / "scripts" / "audit-public-safety.py",
                     self.repo / "scripts" / "audit-public-safety.py")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True)
        self._orig = (mod.REPO_ROOT, mod.AUDIT_SCRIPT, mod.DEFAULT_CONFIG)
        mod.REPO_ROOT = self.repo
        mod.AUDIT_SCRIPT = self.repo / "scripts" / "audit-public-safety.py"
        mod.DEFAULT_CONFIG = self.repo / "sync.config.local.json"

    def tearDown(self):
        mod.REPO_ROOT, mod.AUDIT_SCRIPT, mod.DEFAULT_CONFIG = self._orig
        self.tmp.cleanup()

    def write_config(self, data):
        path = self.repo / "sync.config.local.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run_main(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mod.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def git_add_all(self):
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)

    def test_mirror_is_byte_exact_and_ignores_global_rules(self):
        src = self.root / "src.txt"
        raw = "hello\r\n世界\x00tail".encode("utf-8")
        src.write_bytes(raw)
        cfg = self.write_config({
            "replacements": [{"from": "hello", "to": "CHANGED"}],
            "files": [{"source": str(src), "target": "docs/mirror.txt", "mode": "mirror"}],
        })
        rc, _, err = self.run_main(["--config", str(cfg)])
        self.assertEqual(rc, 0, err)
        self.assertEqual((self.repo / "docs" / "mirror.txt").read_bytes(), raw)

    def test_transform_global_and_per_file_override(self):
        a = self.root / "a.txt"
        b = self.root / "b.txt"
        a.write_text("SECRET Foo\n", encoding="utf-8")
        b.write_text("SECRET Foo\n", encoding="utf-8")
        cfg = self.write_config({
            "replacements": [
                {"from": "SECRET", "to": "PUBLIC"},
                {"mode": "regex", "pattern": r"\bFoo\b", "to": "Bar", "flags": "i"},
            ],
            "files": [
                {"source": str(a), "target": "docs/a.txt", "mode": "transform"},
                {
                    "source": str(b),
                    "target": "docs/b.txt",
                    "mode": "transform",
                    "replacements": False,
                    "extraReplacements": [{"from": "SECRET", "to": "LOCAL"}],
                },
            ],
        })
        rc, _, err = self.run_main(["--config", str(cfg)])
        self.assertEqual(rc, 0, err)
        self.assertEqual((self.repo / "docs" / "a.txt").read_text(encoding="utf-8"), "PUBLIC Bar\n")
        self.assertEqual((self.repo / "docs" / "b.txt").read_text(encoding="utf-8"), "LOCAL Foo\n")

    def test_ignore_entries_and_watched_dir_untracked_detection(self):
        watched = self.root / "watched"
        watched.mkdir()
        (watched / "mapped.txt").write_text("ok\n", encoding="utf-8")
        (watched / "private.txt").write_text("private\n", encoding="utf-8")
        (watched / "temp.log").write_text("log\n", encoding="utf-8")
        (watched / "new.py").write_text("print('new')\n", encoding="utf-8")
        cfg = self.write_config({
            "watched_dirs": [str(watched)],
            "files": [
                {"source": str(watched / "mapped.txt"), "target": "docs/mapped.txt", "mode": "mirror"},
                {"source": str(watched / "private.txt"), "mode": "ignore"},
            ],
        })
        rc, out, _ = self.run_main(["--config", str(cfg), "--check-drift", "--json"])
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertEqual(report["untracked"], [str(watched / "new.py")])
        self.assertEqual(report["changed"]["mirror"], ["docs/mapped.txt"])
        self.assertEqual(report["changed"]["transform"], [])
        rc, _, _ = self.run_main(["--config", str(cfg), "--check-drift", "--strict-untracked"])
        self.assertEqual(rc, 2)

        cfg2 = self.write_config({
            "watched_dirs": [str(watched)],
            "files": [
                {"source": str(watched / "mapped.txt"), "target": "docs/mapped.txt", "mode": "mirror"},
                {"source": str(watched / "private.txt"), "mode": "ignore"},
                {"source": str(watched / "new.py"), "mode": "ignore"},
            ],
        })
        rc, out, _ = self.run_main(["--config", str(cfg2), "--check-drift", "--json"])
        self.assertEqual(rc, 1)  # still mirror drift (target missing)
        self.assertEqual(json.loads(out)["untracked"], [])
        rc, _, _ = self.run_main(["--config", str(cfg2), "--check-drift", "--strict-untracked"])
        self.assertEqual(rc, 1)

    def test_check_drift_json_clean_after_sync(self):
        src = self.root / "src.txt"
        src.write_text("clean content\n", encoding="utf-8")
        cfg = self.write_config({
            "files": [{"source": str(src), "target": "docs/clean.txt", "mode": "mirror"}],
        })
        rc, out, _ = self.run_main(["--config", str(cfg), "--check-drift", "--json"])
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertEqual(report["summary"]["mirror_changed"], 1)
        self.assertEqual(report["untracked"], [])
        self.assertFalse(report["ok"])
        rc, _, err = self.run_main(["--config", str(cfg)])
        self.assertEqual(rc, 0, err)
        rc, out, _ = self.run_main(["--config", str(cfg), "--check-drift", "--json"])
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertEqual(report["summary"]["changed"], 0)

    def test_audit_failure_blocks_write(self):
        rules = self.root / "rules.json"
        rules.write_text(json.dumps({
            "version": 1,
            "literals": [{"name": "test-needle", "value": "PRIVATE_NEEDLE"}],
        }), encoding="utf-8")
        src = self.root / "bad.txt"
        src.write_text("contains PRIVATE_NEEDLE\n", encoding="utf-8")
        target = self.repo / "docs" / "bad.txt"
        target.write_text("original\n", encoding="utf-8")
        cfg = self.write_config({
            "audit": {"rules": str(rules)},
            "files": [{"source": str(src), "target": "docs/bad.txt", "mode": "mirror"}],
        })
        rc, _, err = self.run_main(["--config", str(cfg)])
        self.assertEqual(rc, 1)
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")
        self.assertIn("BLOCKED", err)

    def test_post_audit_failure_rolls_back_written_files(self):
        src = self.root / "src.txt"
        src.write_text("new content\n", encoding="utf-8")
        target = self.repo / "docs" / "target.txt"
        target.write_text("old content\n", encoding="utf-8")
        cfg = self.write_config({
            "files": [{"source": str(src), "target": "docs/target.txt", "mode": "mirror"}],
        })
        with mock.patch.object(mod, "run_audit_on_temp", return_value=0), \
             mock.patch.object(mod, "run_audit_in_repo", return_value=1):
            rc, _, err = self.run_main(["--config", str(cfg)])
        self.assertEqual(rc, 1)
        self.assertEqual(target.read_text(encoding="utf-8"), "old content\n")
        self.assertIn("rolled back", err)

    def test_dry_run_does_not_write(self):
        src = self.root / "src.txt"
        src.write_text("new content\n", encoding="utf-8")
        cfg = self.write_config({
            "files": [{"source": str(src), "target": "docs/dry.txt", "mode": "mirror"}],
        })
        rc, out, err = self.run_main(["--config", str(cfg), "--dry-run"])
        self.assertEqual(rc, 0, err)
        self.assertFalse((self.repo / "docs" / "dry.txt").exists())
        self.assertIn("NOT modified", out)


if __name__ == "__main__":
    unittest.main()
