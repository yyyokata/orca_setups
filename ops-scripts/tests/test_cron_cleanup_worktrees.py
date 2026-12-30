#!/usr/bin/env python3
"""Compact table-driven tests for cron_cleanup_worktrees.py using real temp git repos."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "ops-scripts" / "cron_cleanup_worktrees.py"
ACTION_KEYS = ("action1_git_worktree", "action2_workspace_metadata", "action3a_prune",
               "action3b_scratch_worktree", "action4_repo_hide", "action5_completed_cleanup")
OLD_HOURS = 30


def git(cwd, *args):
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError(f"git {args} failed: {p.stderr.strip()}")
    return p.stdout.strip()


def ms_hours_ago(hours):
    return int((time.time() - hours * 3600) * 1000)


def write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TempRootCase(unittest.TestCase):
    def setUp(self):
        base = "/var/tmp" if os.path.isdir("/var/tmp") and os.access("/var/tmp", os.W_OK) else str(REPO_ROOT)
        self._tmp = tempfile.TemporaryDirectory(prefix="ccw-test-", dir=base)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.workspace = self.root / "Workspace"
        self.workspace.mkdir()
        self.mod = self.load_module()
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}

    def load_module(self, profile=None):
        prof = self.root / "profile.json"
        prof.write_text(json.dumps(profile or {"worktree_cleanup": {}}), encoding="utf-8")
        env = dict(os.environ, HOME=str(self.home), PATH=os.environ.get("PATH", "/usr/bin:/bin"),
                   ORCA_LOCAL_PROFILE=str(prof), ORCA_ROOT=str(self.root / "orca"),
                   ORCA_UTILITY_BOT_DIR=str(self.root / "utility"), WORKSPACE_ROOT=str(self.workspace),
                   ORCA_WORKTREE_MAIN_REPOS="", ORCA_WORKTREE_PERMANENT_ROOTS="")
        with mock.patch.dict(os.environ, env, clear=True):
            spec = importlib.util.spec_from_file_location("cron_cleanup_worktrees_under_test", SCRIPT)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        mod.WORKSPACE_ROOT = str(self.workspace)
        mod.PERMANENT_ROOTS = []
        mod.MAIN_REPOS = []
        mod.BOTS_DIR = str(self.root / "orca" / "bots")
        mod.CHAT_SCRATCH = os.path.realpath(str(self.root / "orca" / "chat-scratch"))
        mod._WORKTREE_PATHS, mod._LOCKED_WT_PATHS = set(), set()
        mod._MRS, mod._ITEMS, mod._COMPLETION_LEDGER_OK = {}, {}, True
        return mod

    def init_main(self, name="main"):
        main = self.root / name
        main.mkdir()
        git(main, "init", "-q")
        git(main, "checkout", "-q", "-b", "main")
        git(main, "config", "user.name", "Test User")
        git(main, "config", "user.email", "test@example.invalid")
        (main / "README").write_text("base\n", encoding="utf-8")
        git(main, "add", "README")
        git(main, "commit", "-qm", "base")
        base = git(main, "rev-parse", "HEAD")
        git(main, "update-ref", "refs/remotes/origin/main", base)
        return main, base

    def add_wt(self, main, rel, branch=None, detach=False, base=None):
        wt = (base or self.root) / rel
        wt.parent.mkdir(parents=True, exist_ok=True)
        if detach:
            git(main, "worktree", "add", "-q", "--detach", str(wt))
        else:
            git(main, "worktree", "add", "-q", "-b", branch, str(wt))
        return wt

    def commit(self, wt, name="change.txt", text="change\n"):
        (wt / name).write_text(text, encoding="utf-8")
        git(wt, "add", name)
        git(wt, "commit", "-qm", f"add {name}")
        return git(wt, "rev-parse", "HEAD")

    def age(self, path, hours=OLD_HOURS):
        ts = time.time() - hours * 3600
        os.utime(path, (ts, ts))

    def wt_row(self, rid, path, *, wid=None, display=None, branch="", hours=OLD_HOURS, **kw):
        row = {"id": wid or f"{rid}::{path}", "repoId": rid, "path": str(path),
               "displayName": display or Path(path).name,
               "branch": ("refs/heads/" + branch) if branch else "",
               "isMainWorktree": False, "isPinned": False, "isActive": False,
               "creatorProvenance": {"kind": "host"},
               "lastActivityAt": ms_hours_ago(hours), "createdAt": ms_hours_ago(hours),
               "linkedItems": [], "childWorktreeIds": []}
        row.update(kw)
        return row

    def ps_row(self, wid, rid, *, hours=OLD_HOURS, **kw):
        row = {"worktreeId": wid, "repoId": rid, "workspaceKind": "git", "status": "inactive",
               "isPinned": False, "isActive": False, "agents": [], "liveTerminalCount": 0,
               "hasAttachedPty": False, "unverifiableTerminalCount": 0,
               "creatorProvenance": {"kind": "host"},
               "lastActivityAt": ms_hours_ago(hours), "createdAt": ms_hours_ago(hours)}
        row.update(kw)
        return row

    def repo_row(self, rid, path, display="repo", **kw):
        row = {"id": rid, "kind": "git", "path": str(path), "displayName": display, "hiddenAt": None}
        row.update(kw)
        return row

    def run_orca(self, wl, ps_rows, repos, *, live=False, max_remove=10, review_ttl=2.0,
                 completed_ttl=6.0, general_ttl=24.0, duplicate_ids=(), extra_roots=(),
                 orca="/bin/true", env=None):
        s = self.mod.empty_summary(live, review_ttl, general_ttl, max_remove, completed_ttl)
        budget = {"shared": 0, "action4": 0, "action5": 0}
        ps_by_id = {p["worktreeId"]: p for p in ps_rows}
        repos_by_id = {r["id"]: r for r in repos}
        self.mod.process_orca_worktrees(
            s, wl, ps_by_id, repos_by_id, env or self.env, orca, int(time.time() * 1000),
            review_ttl, general_ttl, max_remove, live, budget, list(extra_roots),
            completed_ttl=completed_ttl, duplicate_repo_ids=set(duplicate_ids))
        return s, budget

    def assert_no_force(self, s):
        for key, act in s["actions"].items():
            for bucket in ("planned", "done", "failed", "deferred_max_remove"):
                for item in act.get(bucket) or []:
                    cmd = item.get("cmd") if isinstance(item, dict) else None
                    if isinstance(cmd, list):
                        self.assertNotIn("--force", cmd, msg=f"--force in {key}:{item}")

    @staticmethod
    def reasons(s):
        return [r["reason"] for r in s["protected_active_or_recent"]]


class DuplicateRepoPolicyTests(TempRootCase):
    def test_detects_visible_linked_repo_with_visible_main_only(self):
        main, _ = self.init_main("main")
        linked = self.add_wt(main, "dup-linked", branch="topic/dup")
        main_repo = self.repo_row("main-id", main, "main")
        dup_repo = self.repo_row("dup-id", linked, "dup")
        found = self.mod.detect_duplicate_repos([main_repo, dup_repo], self.env)
        self.assertEqual(list(found), ["dup-id"])
        self.assertEqual(found["dup-id"]["main"]["id"], "main-id")
        self.assertEqual(found["dup-id"]["main"]["path"], str(main))
        # erdos shape: linked repos visible but main repo not registered visible -> zero hide
        other_main, _ = self.init_main("unregistered-main")
        r16 = self.add_wt(other_main, "erdos-r16", branch="topic/r16")
        mst = self.add_wt(other_main, "erdos-mst", branch="topic/mst")
        self.assertEqual(self.mod.detect_duplicate_repos(
            [self.repo_row("r16-id", r16, "r16"), self.repo_row("mst-id", mst, "mst")], self.env), {})
        self.assertEqual(self.mod.detect_duplicate_repos(
            [dict(main_repo, hiddenAt=123), dup_repo], self.env), {})
        if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK):
            with tempfile.TemporaryDirectory(prefix="ccw-tmp-", dir="/tmp") as tmp:
                tmain = Path(tmp) / "main"
                tmain.mkdir()
                git(tmain, "init", "-q")
                git(tmain, "checkout", "-q", "-b", "main")
                git(tmain, "config", "user.name", "Test User")
                git(tmain, "config", "user.email", "test@example.invalid")
                (tmain / "README").write_text("base\n", encoding="utf-8")
                git(tmain, "add", "README")
                git(tmain, "commit", "-qm", "base")
                tlinked = Path(tmp) / "dup"
                git(tmain, "worktree", "add", "-q", "-b", "topic/dup", str(tlinked))
                repos = [self.repo_row("tmp-main", tmain, "tmp-main"), self.repo_row("tmp-dup", tlinked, "tmp-dup")]
                self.assertEqual(self.mod.detect_duplicate_repos(repos, self.env), {})

    def test_duplicate_hide_protections_and_action4(self):
        main, _ = self.init_main("main")
        linked = self.add_wt(main, "dup-linked", branch="topic/dup")
        main_repo, dup_repo = self.repo_row("main-id", main, "main"), self.repo_row("dup-id", linked, "dup")
        duplicates = {"dup-id": {"duplicate": dup_repo, "main": main_repo}}
        wid = f"dup-id::{linked}"
        base_wt = {"id": wid, "repoId": "dup-id", "path": str(linked), "displayName": "dup",
                   "isPinned": False, "isActive": False, "creatorProvenance": {"kind": "host"}}
        base_ps = {"worktreeId": wid, "repoId": "dup-id", "status": "inactive", "isPinned": False,
                   "isActive": False, "agents": [], "liveTerminalCount": 0, "hasAttachedPty": False,
                   "unverifiableTerminalCount": 0, "creatorProvenance": {"kind": "host"}}

        def run(wt=None, ps=None):
            s = self.mod.empty_summary(False, 2.0, 24.0, 10, 6.0)
            budget = {"shared": 0, "action4": 0, "action5": 0}
            self.mod.process_duplicate_repos(
                s, duplicates, {"dup-id": [wt or base_wt]}, {"dup-id": [ps or base_ps]},
                self.env, "orca-bin", False, budget, 10)
            return s, budget

        self.mod.PERMANENT_ROOTS = [str(linked)]  # repo hide must not be blocked by permanent roots
        s, budget = run()
        self.mod.PERMANENT_ROOTS = []
        planned = s["actions"]["action4_repo_hide"]["planned"]
        self.assertEqual(len(planned), 1)
        item = planned[0]
        self.assertEqual(item["cmd"], ["orca-bin", "repo", "hide", "--repo", "id:dup-id", "--json"])
        self.assertEqual(item["reason"], "duplicate_linked_worktree_repo")
        self.assertEqual(item["main_repo_id"], "main-id")
        self.assertEqual(item["main_repo_path"], str(main))
        self.assertEqual(budget["action4"], 1)
        for wt_kw, ps_kw in (({"creatorProvenance": {"kind": "paired-device"}}, {}),
                             ({}, {"creatorProvenance": {"kind": "paired-device"}})):
            s, _ = run(dict(base_wt, **wt_kw), dict(base_ps, **ps_kw))
            self.assertEqual([p["id"] for p in s["protected_paired_device"]], ["dup-id"])
            self.assertEqual(s["actions"]["action4_repo_hide"]["planned"], [])
        variants = [
            ("wt_isPinned", {"isPinned": True}, {}),
            ("wt_isActive", {"isActive": True}, {}),
            ("ps_isPinned", {}, {"isPinned": True}),
            ("ps_isActive", {}, {"isActive": True}),
            ("ps_status_working", {}, {"status": "working"}),
            ("ps_agent_working", {}, {"agents": [{"state": "working"}]}),
            ("ps_live_terminal", {}, {"liveTerminalCount": 1}),
            ("ps_attached_pty", {}, {"hasAttachedPty": True}),
            ("ps_unverifiable", {}, {"unverifiableTerminalCount": 1}),
        ]
        for label, wt_kw, ps_kw in variants:
            with self.subTest(label=label):
                s, _ = run(dict(base_wt, **wt_kw), dict(base_ps, **ps_kw))
                self.assertEqual(s["actions"]["action4_repo_hide"]["planned"], [])
                rec = [r for r in s["protected_active_or_recent"] if r["reason"] == "dup_repo_active_session"]
                self.assertEqual(len(rec), 1)
                self.assertEqual(rec[0]["source"], "repo")

    def test_duplicate_registration_dedupes_action1_and_keeps_protections(self):
        main, _ = self.init_main("main")
        wt_path = self.add_wt(main, "wt-plain", branch="topic/plain-task")
        self.commit(wt_path, "u.txt")
        self.age(wt_path, OLD_HOURS)
        dup_linked = self.add_wt(main, "dup-linked", branch="topic/dup")
        main_repo, dup_repo = self.repo_row("main-id", main, "main"), self.repo_row("dup-id", dup_linked, "dup")
        wid_main, wid_dup = f"main-id::{wt_path}", f"dup-id::{wt_path}"
        wl = [self.wt_row("dup-id", wt_path, wid=wid_dup, display="plain-task", branch="topic/plain-task", hours=OLD_HOURS),
              self.wt_row("main-id", wt_path, wid=wid_main, display="plain-task", branch="topic/plain-task", hours=OLD_HOURS)]
        ps = [self.ps_row(wid_main, "main-id", hours=OLD_HOURS), self.ps_row(wid_dup, "dup-id", hours=OLD_HOURS)]
        s, budget = self.run_orca(wl, ps, [main_repo, dup_repo], duplicate_ids={"dup-id"})
        planned = s["actions"]["action1_git_worktree"]["planned"]
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]["id"], wid_main)
        self.assertEqual(budget["shared"], 1)
        # hidden duplicate registration is not in duplicate_ids but visible main entry still wins
        hidden_dup = dict(dup_repo, hiddenAt=123)
        s, budget = self.run_orca(wl, ps, [main_repo, hidden_dup], duplicate_ids=())
        self.assertEqual([i["id"] for i in s["actions"]["action1_git_worktree"]["planned"]], [wid_main])
        self.assertEqual(budget["shared"], 1)
        ps_active = [self.ps_row(wid_main, "main-id", hours=OLD_HOURS),
                     self.ps_row(wid_dup, "dup-id", hours=OLD_HOURS, status="working")]
        s, budget = self.run_orca(wl, ps_active, [main_repo, dup_repo], duplicate_ids={"dup-id"})
        self.assertEqual(s["actions"]["action1_git_worktree"]["planned"], [])
        self.assertIn("working", self.reasons(s))
        (wt_path / "dirty.txt").write_text("x", encoding="utf-8")
        self.age(wt_path, OLD_HOURS)
        s, _ = self.run_orca(wl, ps, [main_repo, dup_repo], duplicate_ids={"dup-id"})
        self.assertEqual(s["actions"]["action1_git_worktree"]["planned"], [])
        self.assertEqual(len([x for x in s["skipped_dirty"] if x["path"] == str(wt_path)]), 1)
        self.assert_no_force(s)


class WorktreeTtlPolicyTests(TempRootCase):
    LEDGER_ACTIVE = ({42: ("in_progress", [])}, {})
    LEDGER_COMPLETED = ({43: ("done", [("any/repo", 7)])}, {("any/repo", 7): "merged"})

    def _orca_case(self, main, base, *, rel, branch, display, hours, extra_commit=True, ledger=None, **wt_kw):
        wt = self.add_wt(main, rel, branch=branch)
        sha = self.commit(wt, "unpushed.txt") if extra_commit else base
        self.age(wt, hours)
        self.mod._ITEMS, self.mod._MRS = ledger or ({}, {})
        rid = "repo-1"
        repo = self.repo_row(rid, main)
        wid = f"{rid}::{wt}"
        wl = [self.wt_row(rid, wt, wid=wid, display=display, branch=branch, hours=hours, **wt_kw)]
        ps = [self.ps_row(wid, rid, hours=hours)]
        return wt, sha, repo, wl, ps

    def test_orca_ttl_policy_table(self):
        main, base = self.init_main("main")
        cases = [
            ("review_active_ref", dict(rel="wt-review-a", branch="topic/review-a", display="item42-review-a",
                                       hours=3, ledger=self.LEDGER_ACTIVE), "planned",
             dict(review=True, delete_branch=False, preserve_branch=True, ttl_hours=2.0)),
            ("review_unknown_ref", dict(rel="wt-review-b", branch="topic/review-b", display="item999-review-b",
                                        hours=3), "planned",
             dict(review=True, delete_branch=False, preserve_branch=True, ttl_hours=2.0)),
            ("completed_unpushed", dict(rel="wt-done-a", branch="topic/done-task", display="item43-done-task",
                                        hours=7, ledger=self.LEDGER_COMPLETED), "planned",
             dict(review=False, delete_branch=False, preserve_branch=True, ttl_hours=6.0)),
            ("completed_clean_branch", dict(rel="wt-done-b", branch="topic/done-clean", display="item43-done-clean",
                                            hours=7, extra_commit=False, ledger=self.LEDGER_COMPLETED), "planned",
             dict(review=False, delete_branch=True, preserve_branch=False, ttl_hours=6.0)),
            ("general_24h", dict(rel="wt-plain", branch="topic/plain-task", display="plain-task", hours=25),
             "planned", dict(review=False, delete_branch=False, preserve_branch=True, ttl_hours=24.0)),
            ("general_below_24h", dict(rel="wt-recent", branch="topic/recent-task", display="recent-task", hours=23),
             "protected", {"reason": "below_general_ttl"}),
            ("general_active_ref", dict(rel="wt-active", branch="topic/active-task", display="item42-active-task",
                                        hours=30, ledger=self.LEDGER_ACTIVE), "protected", {"reason": "active_item_or_mr"}),
            ("general_unknown_ref", dict(rel="wt-unknown", branch="topic/unknown-task", display="item999-unknown-task",
                                         hours=30), "protected", {"reason": "unknown_item_or_mr"}),
        ]
        for label, kw, expect, details in cases:
            with self.subTest(label=label):
                wt, sha, repo, wl, ps = self._orca_case(main, base, **kw)
                s, _ = self.run_orca(wl, ps, [repo])
                planned = s["actions"]["action1_git_worktree"]["planned"]
                if expect == "planned":
                    self.assertEqual(len(planned), 1)
                    item = planned[0]
                    for key, val in details.items():
                        self.assertEqual(item[key], val)
                    self.assertEqual(item["branch"], kw["branch"])
                    if details["delete_branch"]:
                        self.assertIn("--delete-branch", item["cmd"])
                    else:
                        self.assertNotIn("--delete-branch", item["cmd"])
                    if kw.get("extra_commit", True):
                        self.assertGreater(item["unpushed"], 0)
                    else:
                        self.assertEqual(item["unpushed"], 0)
                else:
                    self.assertEqual(planned, [])
                    self.assertIn(details["reason"], self.reasons(s))
                self.assert_no_force(s)

    def test_action2_workspace_metadata_uses_24h_general_ttl(self):
        rid, wid = "folder-1", f"folder-1::{self.workspace}::workspace:abc"
        repo = {"id": rid, "kind": "folder", "path": str(self.workspace), "displayName": "Workspace", "hiddenAt": None}
        for hours, expect_planned in ((25, True), (23, False)):
            with self.subTest(hours=hours):
                wt = {"id": wid, "repoId": rid, "path": str(self.workspace), "displayName": "Workspace",
                      "creatorProvenance": {"kind": "host"}, "isPinned": False, "isActive": False,
                      "isMainWorktree": False, "linkedItems": [], "childWorktreeIds": [],
                      "lastActivityAt": ms_hours_ago(hours), "createdAt": ms_hours_ago(hours)}
                ps = self.ps_row(wid, rid, hours=hours, workspaceKind="folder")
                s, _ = self.run_orca([wt], [ps], [repo])
                planned = s["actions"]["action2_workspace_metadata"]["planned"]
                self.assertEqual(len(planned), 1 if expect_planned else 0)
                if expect_planned:
                    self.assertEqual(planned[0]["cmd"],
                                     ["/bin/true", "worktree", "rm", "--worktree", f"id:{wid}", "--json"])
                else:
                    self.assertIn("below_general_ttl", self.reasons(s))

    def test_native_external_ttl_policy_table(self):
        self.mod.WORKSPACE_ROOT = str(self.workspace)
        cases = [
            ("review_active_ref", "framework/torch-review-a-item42", "topic/review-a", 3,
             self.LEDGER_ACTIVE, "planned", dict(review=True, ttl_hours=2.0)),
            ("review_unknown_ref", "framework/torch-review-b-item999", "topic/review-b", 3,
             None, "planned", dict(review=True, ttl_hours=2.0)),
            ("completed_unpushed", "framework/torch-item43-done-task", "topic/done-task", 7,
             self.LEDGER_COMPLETED, "planned", dict(review=False, ttl_hours=6.0)),
            ("general_24h", "framework/torch-plain-task", "topic/plain-task", 25,
             None, "planned", dict(review=False, ttl_hours=24.0)),
            ("general_below_24h", "framework/torch-recent-task", "topic/recent-task", 23,
             None, "protected", dict(reason="below_general_ttl")),
            ("general_active_ref", "framework/torch-item42-active-task", "topic/active-task", 30,
             self.LEDGER_ACTIVE, "protected", dict(reason="active_item_or_mr")),
            ("general_unknown_ref", "framework/torch-item999-unknown-task", "topic/unknown-task", 30,
             None, "protected", dict(reason="unknown_item_or_mr")),
            ("dirty", "framework/torch-dirty-task", "topic/dirty-task", 30, None, "skipped_dirty", {}),
            ("detached_unreachable", "framework/torch-detached-task", None, 30, None,
             "skipped_unreachable_detached", {}),
        ]
        for idx, (label, rel, branch, hours, ledger, expect, details) in enumerate(cases):
            with self.subTest(label=label):
                main, _ = self.init_main(f"main-{idx}")
                if branch is None:
                    wt = self.add_wt(main, rel, detach=True, base=self.workspace)
                    self.commit(wt, "orphan.txt")
                else:
                    wt = self.add_wt(main, rel, branch=branch, base=self.workspace)
                    self.commit(wt, "change.txt")
                if expect == "skipped_dirty":
                    (wt / "dirty.txt").write_text("x", encoding="utf-8")
                self.age(wt, hours)
                self.mod._ITEMS, self.mod._MRS = ledger or ({}, {})
                self.mod.MAIN_REPOS = [str(main)]
                s = self.mod.empty_summary(False, 2.0, 24.0, 10, 6.0)
                budget = {"shared": 0, "action4": 0, "action5": 0}
                self.mod.process_native_repos(
                    s, set(), self.env, int(time.time() * 1000), 2.0, 10, False, budget,
                    general_ttl=24.0, extra_roots=(), active_paths=(), completed_ttl=6.0)
                planned = s["actions"]["action1_git_worktree"]["planned"]
                if expect == "planned":
                    self.assertEqual(len(planned), 1)
                    item = planned[0]
                    for key, val in details.items():
                        self.assertEqual(item[key], val)
                    self.assertTrue(item["preserve_branch"])
                    self.assertFalse(item["delete_branch"])
                    self.assertGreater(item["unpushed"], 0)
                    self.assertEqual(item["cmd"], ["git", "-C", str(main), "worktree", "remove", str(wt)])
                elif expect == "protected":
                    self.assertEqual(planned, [])
                    self.assertIn(details["reason"], self.reasons(s))
                elif expect == "skipped_dirty":
                    self.assertEqual(planned, [])
                    self.assertTrue(any(x["path"] == str(wt) for x in s["skipped_dirty"]))
                else:
                    self.assertEqual(planned, [])
                    self.assertTrue(any(x["path"] == str(wt) for x in s["skipped_unreachable_detached"]))
                self.assert_no_force(s)

    def test_native_live_removal_preserves_named_branch(self):
        self.mod.WORKSPACE_ROOT = str(self.workspace)
        main, base = self.init_main("main-live")
        wt = self.add_wt(main, "framework/torch-live-task", branch="topic/keep-me", base=self.workspace)
        sha1 = self.commit(wt, "one.txt")
        sha2 = self.commit(wt, "two.txt")
        self.age(wt, OLD_HOURS)
        self.mod.MAIN_REPOS = [str(main)]
        self.mod._ITEMS, self.mod._MRS = {}, {}
        s = self.mod.empty_summary(True, 2.0, 24.0, 10, 6.0)
        budget = {"shared": 0, "action4": 0, "action5": 0}
        self.mod.process_native_repos(
            s, set(), self.env, int(time.time() * 1000), 2.0, 10, True, budget,
            general_ttl=24.0, extra_roots=(), active_paths=(), completed_ttl=6.0)
        done = s["actions"]["action1_git_worktree"]["done"]
        self.assertEqual(len(done), 1, msg=s["actions"]["action1_git_worktree"]["failed"])
        self.assertFalse(wt.exists())
        self.assertEqual(git(main, "rev-parse", "--verify", "refs/heads/topic/keep-me"), sha2)
        self.assertEqual(git(main, "log", "--format=%H", "refs/heads/topic/keep-me").splitlines(), [sha2, sha1, base])
        self.assertEqual(git(main, "rev-parse", "--verify", "refs/heads/main"), base)
        self.assert_no_force(s)

    def test_orca_live_removal_preserves_named_branch(self):
        main, base = self.init_main("main-live")
        wt = self.add_wt(main, "wt-unpushed", branch="topic/keep-me")
        sha1 = self.commit(wt, "one.txt")
        sha2 = self.commit(wt, "two.txt")
        self.age(wt, OLD_HOURS)
        log = self.root / "stub.log"
        stub = self.root / "bin" / "orca-stub"
        write_exec(stub, f"""#!{sys.executable}
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:2] == ["worktree", "rm"]:
    if "--force" in args:
        print(json.dumps({{"ok": False, "error": "force forbidden"}})); sys.exit(1)
    wid = args[args.index("--worktree") + 1]
    path = wid.split("::", 1)[1] if "::" in wid else wid
    p = subprocess.run(["git", "-C", os.environ["STUB_MAIN_REPO"], "worktree", "remove", path],
                       capture_output=True, text=True)
    if p.returncode != 0:
        print(json.dumps({{"ok": False, "error": p.stderr.strip()}})); sys.exit(1)
    print(json.dumps({{"ok": True, "result": {{"removed": True}}}})); sys.exit(0)
print(json.dumps({{"ok": True, "result": {{}}}}))
""")
        rid = "repo-live"
        repo = self.repo_row(rid, main)
        wid = f"{rid}::{wt}"
        wl = [self.wt_row(rid, wt, wid=wid, display="plain-task", branch="topic/keep-me", hours=OLD_HOURS)]
        ps = [self.ps_row(wid, rid, hours=OLD_HOURS)]
        env = dict(self.env, STUB_LOG=str(log), STUB_MAIN_REPO=str(main))
        s, _ = self.run_orca(wl, ps, [repo], live=True, orca=str(stub), env=env)
        done = s["actions"]["action1_git_worktree"]["done"]
        self.assertEqual(len(done), 1, msg=s["actions"]["action1_git_worktree"]["failed"])
        item = done[0]
        self.assertFalse(item["delete_branch"])
        self.assertTrue(item["preserve_branch"])
        self.assertNotIn("--delete-branch", item["cmd"])
        self.assertFalse(wt.exists())
        self.assertEqual(git(main, "rev-parse", "--verify", "refs/heads/topic/keep-me"), sha2)
        self.assertEqual(git(main, "log", "--format=%H", "refs/heads/topic/keep-me").splitlines(), [sha2, sha1, base])
        self.assertNotIn("--delete-branch", log.read_text(encoding="utf-8"))
        self.assertNotIn("--force", log.read_text(encoding="utf-8"))
        self.assert_no_force(s)

    def test_orca_guards_dirty_detached_and_no_force(self):
        main, _ = self.init_main("main")
        rid = "repo-1"
        repo = self.repo_row(rid, main)
        wt = self.add_wt(main, "wt-guard", branch="topic/plain-task")
        self.commit(wt, "u.txt")
        self.age(wt, OLD_HOURS)
        wid = f"{rid}::{wt}"
        base_wt = self.wt_row(rid, wt, wid=wid, display="plain-task", branch="topic/plain-task", hours=OLD_HOURS)
        base_ps = self.ps_row(wid, rid, hours=OLD_HOURS)
        (wt / "README").write_text("dirty\n", encoding="utf-8")
        self.age(wt, OLD_HOURS)
        s, _ = self.run_orca([base_wt], [base_ps], [repo])
        self.assertEqual(s["actions"]["action1_git_worktree"]["planned"], [])
        self.assertTrue(any(x["path"] == str(wt) for x in s["skipped_dirty"]))
        git(wt, "checkout", "--", "README")
        (wt / "untracked.txt").write_text("x", encoding="utf-8")
        self.age(wt, OLD_HOURS)
        s, _ = self.run_orca([base_wt], [base_ps], [repo])
        self.assertTrue(any(x["path"] == str(wt) for x in s["skipped_dirty"]))
        (wt / "untracked.txt").unlink()
        dwt = self.add_wt(main, "wt-detached", detach=True)
        self.commit(dwt, "orphan.txt")
        self.age(dwt, OLD_HOURS)
        dwid = f"{rid}::{dwt}"
        s, _ = self.run_orca(
            [self.wt_row(rid, dwt, wid=dwid, display="detached-task", branch="", hours=OLD_HOURS)],
            [self.ps_row(dwid, rid, hours=OLD_HOURS)], [repo])
        self.assertEqual(s["actions"]["action1_git_worktree"]["planned"], [])
        self.assertTrue(any(x["path"] == str(dwt) for x in s["skipped_unreachable_detached"]))
        variants = [
            ("wt_pinned", {"isPinned": True}, {}, "pinned_or_active"),
            ("wt_active", {"isActive": True}, {}, "pinned_or_active"),
            ("ps_pinned", {}, {"isPinned": True}, "pinned_or_active"),
            ("ps_working", {}, {"status": "working"}, "working"),
            ("agent_working", {}, {"agents": [{"state": "working"}]}, "working"),
            ("live_terminal", {}, {"liveTerminalCount": 1}, "live_terminal_or_pty"),
            ("attached_pty", {}, {"hasAttachedPty": True}, "live_terminal_or_pty"),
            ("unverifiable_terminal", {}, {"unverifiableTerminalCount": 1}, "live_terminal_or_pty"),
            ("locked", {"locked": True}, {}, "worktree_locked"),
            ("paired_wt", {"creatorProvenance": {"kind": "paired-device"}}, {}, "paired"),
            ("paired_ps", {}, {"creatorProvenance": {"kind": "paired-device"}}, "paired"),
            ("review_with_active_guard", {"displayName": "item42-review-a", "isActive": True}, {}, "pinned_or_active"),
        ]
        for label, wt_kw, ps_kw, expect in variants:
            with self.subTest(label=label):
                s, _ = self.run_orca([dict(base_wt, **wt_kw)], [dict(base_ps, **ps_kw)], [repo])
                self.assertEqual(s["actions"]["action1_git_worktree"]["planned"], [])
                if expect == "paired":
                    self.assertTrue(any(x["id"] == wid for x in s["protected_paired_device"]))
                else:
                    self.assertIn(expect, self.reasons(s))
                self.assert_no_force(s)

    def test_review_identification_dev_guard_and_tokens(self):
        mod = self.mod
        negatives = [
            ({"displayName": "feat-python-static-review", "branch": "refs/heads/feat/python-static-review"}, None,
             "feat-python-static-review", ""),
            ({"displayName": "fix-something-review", "branch": "refs/heads/fix/something"}, None,
             "fix-something-review", ""),
            ({"displayName": "task-a2-review", "branch": "refs/heads/topic/task-a2-review"}, None,
             "task-a2-review", ""),
            ({"displayName": "review-a", "branch": "refs/heads/topic/review-a"},
             {"agents": [{"taskTitle": "[action:A2] review seat"}]}, "review-a", ""),
            ({"displayName": "plain", "branch": ""}, None, "plain", "feat/x-review"),
        ]
        for wt, ps, base, hint in negatives:
            with self.subTest(neg=base):
                self.assertFalse(mod.is_review_worktree(wt, ps, f"/x/{base}", False, branch_hint=hint))
        positives = ["review", "review-a", "evidence-context", "facts-a1", "r2-review-b", "readonly",
                     "read-only", "snapshot", "trace-x", "verify-gpt", "find-a3", "a1", "a3", "a4"]
        for token in positives:
            with self.subTest(pos=token):
                self.assertTrue(mod.is_review_worktree(
                    {"displayName": token, "branch": "refs/heads/topic/plain"}, None, f"/x/{token}", False))
        main, _ = self.init_main("main")
        wt = self.add_wt(main, "task-a2-review", branch="topic/task-a2-review")
        self.commit(wt, "u.txt")
        self.age(wt, 3)
        rid = "repo-1"
        wid = f"{rid}::{wt}"
        s, _ = self.run_orca(
            [self.wt_row(rid, wt, wid=wid, display="task-a2-review", branch="topic/task-a2-review", hours=3)],
            [self.ps_row(wid, rid, hours=3)], [self.repo_row(rid, main)])
        self.assertEqual(s["actions"]["action1_git_worktree"]["planned"], [])
        self.assertIn("below_general_ttl", self.reasons(s))

    def test_action5_non_git_evidence_dir_stays_fail_closed(self):
        art = self.root / "artifacts" / "evidence-sample"
        art.mkdir(parents=True)
        (art / "note.txt").write_text("x", encoding="utf-8")
        self.age(art, OLD_HOURS)
        self.mod.ARTIFACT_GLOBS = [{"glob": str(self.root / "artifacts" / "*")}]
        self.mod.GRACE_ARTIFACT_H = 0.0
        s = self.mod.empty_summary(False, 2.0, 24.0, 10, 6.0)
        budget = {"shared": 0, "action4": 0, "action5": 0}
        self.mod.process_completed_cleanup(
            s, [], {}, {}, self.env, "/bin/true", int(time.time() * 1000), False, budget, [])
        self.assertEqual(s["actions"]["action5_completed_cleanup"]["planned"], [])
        self.assertIn("artifact_not_completed", self.reasons(s))

    def test_cli_dry_run_end_to_end_json(self):
        main, base = self.init_main("main")
        wt_plain = self.add_wt(main, "wt-plain", branch="topic/plain-task")
        self.commit(wt_plain, "u.txt")
        self.age(wt_plain, 30)
        wt_done = self.add_wt(main, "wt-done", branch="topic/done-task")
        self.commit(wt_done, "u.txt")
        self.age(wt_done, 7)
        wt_review = self.add_wt(main, "wt-review", branch="topic/review-a")
        self.commit(wt_review, "u.txt")
        self.age(wt_review, 3)
        wt_pinned = self.add_wt(main, "wt-pinned", branch="topic/pinned-task")
        self.commit(wt_pinned, "u.txt")
        self.age(wt_pinned, 30)
        dup_linked = self.add_wt(main, "dup-linked", branch="topic/dup")
        self.age(dup_linked, 30)
        other_main, _ = self.init_main("other-main")
        linked_other = self.add_wt(other_main, "linked-other", branch="topic/other")
        self.commit(linked_other, "u.txt")
        self.age(linked_other, 30)
        main_id, dup_id, other_id = "main-id", "dup-id", "other-id"
        repos = [
            self.repo_row(main_id, main, "main"),
            self.repo_row(dup_id, dup_linked, "dup"),
            self.repo_row(other_id, linked_other, "other"),
        ]
        wl = [
            self.wt_row(dup_id, wt_plain, display="plain-task", branch="topic/plain-task", hours=30),
            self.wt_row(main_id, wt_plain, display="plain-task", branch="topic/plain-task", hours=30),
            self.wt_row(dup_id, wt_done, display="item43-done-task", branch="topic/done-task", hours=7),
            self.wt_row(main_id, wt_done, display="item43-done-task", branch="topic/done-task", hours=7),
            self.wt_row(dup_id, wt_review, display="item42-review-a", branch="topic/review-a", hours=3),
            self.wt_row(main_id, wt_review, display="item42-review-a", branch="topic/review-a", hours=3),
            self.wt_row(dup_id, wt_pinned, display="pinned-task", branch="topic/pinned-task", hours=30),
            self.wt_row(main_id, wt_pinned, display="pinned-task", branch="topic/pinned-task", hours=30, isPinned=True),
            self.wt_row(dup_id, dup_linked, display="dup-linked", branch="topic/dup", hours=30),
            self.wt_row(main_id, dup_linked, display="dup-linked", branch="topic/dup", hours=30),
            self.wt_row(other_id, linked_other, display="linked-other", branch="topic/other", hours=30),
        ]
        hours_by_path = {str(wt_plain): 30, str(wt_done): 7, str(wt_review): 3,
                         str(wt_pinned): 30, str(dup_linked): 30, str(linked_other): 30}
        ps = [self.ps_row(w["id"], w["repoId"], hours=hours_by_path[w["path"]]) for w in wl]
        fixture = self.root / "fixture"
        fixture.mkdir()
        (fixture / "worktrees.json").write_text(json.dumps({"ok": True, "result": {"worktrees": wl}}), encoding="utf-8")
        (fixture / "ps.json").write_text(json.dumps({"ok": True, "result": {"worktrees": ps}}), encoding="utf-8")
        (fixture / "repos.json").write_text(json.dumps({"ok": True, "result": {"repos": repos}}), encoding="utf-8")
        stub = self.root / "bin" / "orca-stub"
        write_exec(stub, f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("orca-stub 1.0"); sys.exit(0)
fx = os.environ["FIXTURE_DIR"]
def dump(name):
    print(open(os.path.join(fx, name), encoding="utf-8").read()); sys.exit(0)
if args[:2] == ["worktree", "list"]: dump("worktrees.json")
if args[:2] == ["worktree", "ps"]: dump("ps.json")
if args[:2] == ["repo", "list"]: dump("repos.json")
print(json.dumps({{"ok": True, "result": {{}}}}))
""")
        ledger = self.root / "ledger.sqlite"
        con = sqlite3.connect(ledger)
        con.execute("create table mrs (repo text, iid integer, state text)")
        con.execute("create table item_meta (item_id integer, status text, linked_mrs text)")
        con.execute("insert into mrs values (?,?,?)", ("any/repo", 7, "merged"))
        con.execute("insert into item_meta values (?,?,?)", (42, "in_progress", "[]"))
        con.execute("insert into item_meta values (?,?,?)", (43, "done", json.dumps(["any/repo#7"])))
        con.commit()
        con.close()
        profile = self.root / "e2e-profile.json"
        profile.write_text(json.dumps({"worktree_cleanup": {
            "completed_grace_hours": {"worktree": 4.5}, "mr_ledger_db": str(ledger)}}), encoding="utf-8")
        log, state, lock = self.root / "cleanup.log", self.root / "cleanup-state.json", self.root / "cleanup.lock"
        env = dict(os.environ, HOME=str(self.home), PATH=os.environ.get("PATH", "/usr/bin:/bin"),
                   ORCA_LOCAL_PROFILE=str(profile), ORCA_ROOT=str(self.root / "orca"),
                   ORCA_UTILITY_BOT_DIR=str(self.root / "utility"), WORKSPACE_ROOT=str(self.workspace),
                   ORCA_CLI_COMMAND=str(stub), CLI_HELP_CACHE_DIR=str(self.root / "help-cache"),
                   FIXTURE_DIR=str(fixture), ORCA_WORKTREE_MAIN_REPOS="", ORCA_WORKTREE_PERMANENT_ROOTS="")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--dry-run", "--json",
             "--log-file", str(log), "--state-file", str(state), "--lock-file", str(lock)],
            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        s = json.loads(proc.stdout)
        self.assertTrue(s["ok"])
        self.assertEqual(s["mode"], "dry-run")
        self.assertEqual(s["errors"], [])
        self.assertEqual(s["ttl_hours"], {"review": 2.0, "completed": 4.5, "general": 24.0})
        self.assertFalse(log.exists())
        self.assertFalse(state.exists())
        for key in ACTION_KEYS:
            self.assertIn(key, s["actions"])
        act4 = s["actions"]["action4_repo_hide"]["planned"]
        self.assertEqual([i["id"] for i in act4], [dup_id])
        self.assertEqual(act4[0]["reason"], "duplicate_linked_worktree_repo")
        self.assertEqual(act4[0]["main_repo_id"], main_id)
        self.assertEqual(act4[0]["main_repo_path"], str(main))
        self.assertEqual(act4[0]["cmd"], [str(stub), "repo", "hide", "--repo", f"id:{dup_id}", "--json"])
        act1 = s["actions"]["action1_git_worktree"]["planned"]
        by_path = {}
        for item in act1:
            by_path.setdefault(item["path"], []).append(item)
        self.assertEqual(set(by_path), {str(wt_plain), str(wt_done), str(wt_review)})
        for items in by_path.values():
            self.assertEqual(len(items), 1)
        plain, done, review = (by_path[str(wt_plain)][0], by_path[str(wt_done)][0], by_path[str(wt_review)][0])
        self.assertTrue(plain["id"].startswith(main_id + "::"))
        self.assertEqual((plain["review"], plain["delete_branch"], plain["preserve_branch"], plain["ttl_hours"]),
                         (False, False, True, 24.0))
        self.assertGreater(plain["unpushed"], 0)
        self.assertEqual((done["review"], done["delete_branch"], done["preserve_branch"], done["ttl_hours"]),
                         (False, False, True, 4.5))
        self.assertEqual((review["review"], review["delete_branch"], review["preserve_branch"], review["ttl_hours"]),
                         (True, False, True, 2.0))
        self.assertNotIn("--force", json.dumps(s["actions"]))
        self.assertNotIn("--delete-branch", json.dumps(act1))
        self.assertTrue(any(r["reason"] == "pinned_or_active" and r["path"] == str(wt_pinned)
                            for r in s["protected_active_or_recent"]))
        self.assertFalse(any(i["id"] == other_id for i in act4))
        self.assert_no_force(s)


if __name__ == "__main__":
    unittest.main()
