"""Bridge 单元与 CLI 测试（mock orca，无真实 ~/.orca-relay 依赖）。"""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
for p in (ROOT, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import orca_mock_lib  # noqa: E402
import orca_relay  # noqa: E402

RELAY_SCRIPT = os.path.join(ROOT, "orca_relay.py")
MOCK_ORCA = os.path.join(TESTS_DIR, "mock_orca.py")
CHAT_UUID = "aaaaaaaa-1111-4111-8111-111111111111"
TERMINAL_UUID = "bbbbbbbb-2222-4222-8222-222222222222"


class TestPureHelpers(unittest.TestCase):
    def test_normalize_session_id(self):
        self.assertEqual(
            orca_relay.normalize_session_id(f"orca_session_id:{CHAT_UUID.upper()}"),
            f"orca_session_id:{CHAT_UUID}",
        )
        self.assertEqual(
            orca_relay.normalize_session_id(f"  {CHAT_UUID.upper()} "),
            f"orca_session_id:{CHAT_UUID}",
        )
        self.assertEqual(
            orca_relay.normalize_session_id(f"ORCA_SESSION_ID:{CHAT_UUID}"),
            f"orca_session_id:{CHAT_UUID}",
        )
        self.assertEqual(orca_relay.session_key(f"orca_session_id:{CHAT_UUID.upper()}"), CHAT_UUID)
        self.assertEqual(orca_relay.session_key(CHAT_UUID.upper()), CHAT_UUID)
        for bad in ("", "   ", "not-a-uuid", "orca_session_id:xyz", None):
            with self.assertRaises(orca_relay.ConfigError):
                orca_relay.normalize_session_id(bad)

    def test_no_reply_and_payload(self):
        self.assertTrue(orca_relay.is_no_reply("NO_REPLY"))
        self.assertTrue(orca_relay.is_no_reply("  NO_REPLY \n"))
        self.assertFalse(orca_relay.is_no_reply("NO_REPLY please"))
        self.assertFalse(orca_relay.is_no_reply(""))

        payload = orca_relay.build_injection_payload("alice", "team-sync", "hello peer")
        lines = payload.splitlines()
        self.assertEqual(lines[0], "[Peer Session · from=alice · channel=team-sync]")
        self.assertIn("NO_REPLY", lines[1])
        self.assertIn("自由处理", lines[1])
        # 原消息正文在分隔空行之后
        self.assertEqual(payload.split("\n\n", 1)[1], "hello peer")

    def test_extract_latest_messages(self):
        entries = [
            {"kind": "message", "role": "user", "text": "u1"},
            {"kind": "message", "role": "assistant", "text": "a1"},
            {"kind": "tool", "name": "t1"},
            {"kind": "message", "role": "user", "text": "u2"},
            {"kind": "tool", "name": "t2"},
            {"kind": "message", "role": "assistant", "text": "a2"},
            {"kind": "tool", "name": "t3"},
        ]
        assistant, user, has = orca_relay.extract_latest_messages(entries)
        self.assertEqual(assistant, "a2")
        self.assertEqual(user, "u2")
        self.assertTrue(has)

        # 全部是 tool entry -> 没有 assistant entry
        tools = [{"kind": "tool", "name": f"t{i}"} for i in range(120)]
        assistant, user, has = orca_relay.extract_latest_messages(tools)
        self.assertEqual(assistant, "")
        self.assertEqual(user, "")
        self.assertFalse(has)

    def test_deterministic_ids(self):
        r1 = orca_relay.retry_request_id("chan", 7)
        r2 = orca_relay.retry_request_id("chan", 7)
        r3 = orca_relay.retry_request_id("chan", 8)
        self.assertEqual(r1, r2)
        self.assertNotEqual(r1, r3)
        uuid.UUID(r1)  # 合法 uuid

        c1 = orca_relay.outbound_client_msg_id("chan", "orca_session_id:" + CHAT_UUID, 123, "abc")
        c2 = orca_relay.outbound_client_msg_id("chan", "orca_session_id:" + CHAT_UUID, 123, "abc")
        c3 = orca_relay.outbound_client_msg_id("chan", "orca_session_id:" + CHAT_UUID, 124, "abc")
        self.assertEqual(c1, c2)
        self.assertNotEqual(c1, c3)
        self.assertTrue(c1.startswith("out-"))

        i1 = orca_relay.inbound_reply_client_msg_id("chan", 1, "bob")
        i2 = orca_relay.inbound_reply_client_msg_id("chan", 1, "bob")
        i3 = orca_relay.inbound_reply_client_msg_id("chan", 2, "bob")
        self.assertEqual(i1, i2)
        self.assertNotEqual(i1, i3)

    def test_path_resolution(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                orca_relay.resolve_config_path(), os.path.abspath(os.path.expanduser("~/.orca-relay/config.json"))
            )
            cfg = orca_relay.resolve_config_path()
            self.assertEqual(orca_relay.resolve_state_path(cfg), os.path.join(os.path.dirname(cfg), "state.json"))

        with mock.patch.dict(os.environ, {"ORCA_RELAY_CONFIG": "/tmp/env-relay/config.json"}, clear=True):
            self.assertEqual(orca_relay.resolve_config_path(), "/tmp/env-relay/config.json")
            self.assertEqual(
                orca_relay.resolve_state_path("/tmp/env-relay/config.json"),
                "/tmp/env-relay/state.json",
            )
            self.assertEqual(
                orca_relay.resolve_config_path("/tmp/cli/config.json"), "/tmp/cli/config.json"
            )

    def test_orca_command_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "orca bin")
            with open(fake, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake, 0o755)
            self.assertEqual(orca_relay.OrcaClient(fake).command, [fake])

        parsed = orca_relay.OrcaClient(f"{shlex.quote(sys.executable)} {shlex.quote(MOCK_ORCA)}")
        self.assertEqual(parsed.command, [sys.executable, MOCK_ORCA])
        with self.assertRaises(orca_relay.ConfigError):
            orca_relay.OrcaClient("   ")


class TestStateStore(unittest.TestCase):
    def test_atomic_updates_under_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "state.json")
            store = orca_relay.StateStore(state_path)
            store.ensure_exists()
            store.set_channel(
                "c",
                orca_relay.new_channel_state(
                    {"session": "orca_session_id:" + CHAT_UUID, "mode": "auto", "prefix": ">>sync", "max_hops": 0}
                ),
            )

            def worker(idx):
                def mut(ch):
                    ch.setdefault("pending_outbox", []).append({"client_msg_id": f"id-{idx}"})

                store.mutate_channel("c", mut)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            state = store.read()
            ids = sorted(p["client_msg_id"] for p in state["channels"]["c"]["pending_outbox"])
            self.assertEqual(ids, sorted(f"id-{i}" for i in range(12)))
            mode = stat.S_IMODE(os.stat(state_path).st_mode)
            self.assertEqual(mode, 0o600)
            # 原子写入不留临时文件
            leftovers = [n for n in os.listdir(tmp) if n.startswith(".tmp-")]
            self.assertEqual(leftovers, [])


def _cli_env(tmp: str, mock_state: str, config_path: str | None = None, extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env["HOME"] = tmp
    env["XDG_CONFIG_HOME"] = os.path.join(tmp, ".config")
    env["XDG_STATE_HOME"] = os.path.join(tmp, ".state")
    env["ORCA_CLI_COMMAND"] = f"{shlex.quote(sys.executable)} {shlex.quote(MOCK_ORCA)}"
    env["MOCK_ORCA_STATE"] = mock_state
    env.pop("ORCA_RELAY_CONFIG", None)
    env.pop("MY_RELAY_TOKEN", None)
    if config_path is not None:
        env["ORCA_RELAY_CONFIG"] = config_path
    if extra:
        env.update(extra)
    return env


def run_cli(env: dict, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, RELAY_SCRIPT, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class TestBridgeCli(unittest.TestCase):
    def setUp(self):
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = self.tmp_ctx.name
        self.mock_state = os.path.join(self.tmp, "orca_state.json")
        orca_mock_lib.create_state_file(
            self.mock_state,
            [
                orca_mock_lib.make_agent(
                    CHAT_UUID,
                    kind="chat",
                    state="done",
                    updated_at=123456,
                    last_assistant_message="historic answer",
                    entries=[
                        {"kind": "message", "role": "user", "text": "old q"},
                        {"kind": "message", "role": "assistant", "text": "historic answer"},
                    ],
                ),
                orca_mock_lib.make_agent(TERMINAL_UUID, kind="terminal", state="done", updated_at=99),
            ],
        )

    def test_init_isolation_and_no_plaintext_token(self):
        cfg_dir = os.path.join(self.tmp, "cfgdir")
        config_path = os.path.join(cfg_dir, "config.json")
        env = _cli_env(
            self.tmp,
            self.mock_state,
            config_path=config_path,
            extra={"MY_RELAY_TOKEN": "dummy-relay-token-value"},
        )
        proc = run_cli(env, "init", "--hub-url", "http://127.0.0.1:9/", "--peer", "alice", "--token-env", "MY_RELAY_TOKEN")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.exists(config_path))
        self.assertEqual(stat.S_IMODE(os.stat(config_path).st_mode), 0o600)
        # state.json 默认与配置同目录，且不触碰真实 ~/.orca-relay
        state_path = os.path.join(cfg_dir, "state.json")
        self.assertTrue(os.path.exists(state_path))
        with open(config_path, "r", encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("dummy-relay-token-value", raw)
        cfg = json.loads(raw)
        self.assertEqual(cfg["hub_url"], "http://127.0.0.1:9")
        self.assertEqual(cfg["peer"], "alice")
        self.assertEqual(cfg["token_env"], "MY_RELAY_TOKEN")
        self.assertEqual(cfg["channels"], {})

        # 已存在时拒绝覆盖，--force 允许
        proc2 = run_cli(env, "init", "--hub-url", "http://127.0.0.1:9", "--peer", "alice", "--token-env", "MY_RELAY_TOKEN")
        self.assertNotEqual(proc2.returncode, 0)
        proc3 = run_cli(
            env,
            "init",
            "--hub-url",
            "http://127.0.0.1:9",
            "--peer",
            "bob",
            "--token-env",
            "MY_RELAY_TOKEN",
            "--force",
        )
        self.assertEqual(proc3.returncode, 0, proc3.stderr)

        # 显式 --config 优先于环境变量
        other_cfg = os.path.join(self.tmp, "other", "config.json")
        proc4 = run_cli(
            env,
            "--config",
            other_cfg,
            "init",
            "--hub-url",
            "http://127.0.0.1:9",
            "--peer",
            "carol",
            "--token-env",
            "MY_RELAY_TOKEN",
        )
        self.assertEqual(proc4.returncode, 0, proc4.stderr)
        self.assertTrue(os.path.exists(other_cfg))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "other", "state.json")))

    def test_bind_validation_prefix_list_status_unbind(self):
        config_path = os.path.join(self.tmp, "relay", "config.json")
        env = _cli_env(self.tmp, self.mock_state, config_path=config_path)
        proc = run_cli(env, "init", "--hub-url", "http://127.0.0.1:9", "--peer", "alice", "--token-env", "MY_RELAY_TOKEN")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # terminal session 拒绝绑定
        proc = run_cli(env, "bind", "chan-a", f"orca_session_id:{TERMINAL_UUID}")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("terminal", proc.stderr)
        self.assertIn("chat", proc.stderr)

        # 不存在的 session 拒绝绑定
        missing = "cccccccc-3333-4333-8333-333333333333"
        proc = run_cli(env, "bind", "chan-a", f"orca_session_id:{missing}")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("未在本机", proc.stderr)

        # 非法 session id
        proc = run_cli(env, "bind", "chan-a", "not-a-uuid")
        self.assertNotEqual(proc.returncode, 0)

        # 裸大写 uuid 归一化绑定 + snapshot
        proc = run_cli(
            env,
            "bind",
            "chan-a",
            CHAT_UUID.upper(),
            "--mode",
            "prefix",
            "--prefix",
            ">>sync",
            "--max-hops",
            "3",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        info = json.loads(proc.stdout)
        self.assertEqual(info["channel"], "chan-a")
        self.assertEqual(info["binding"]["session"], f"orca_session_id:{CHAT_UUID}")
        self.assertEqual(info["binding"]["mode"], "prefix")
        self.assertEqual(info["binding"]["max_hops"], 3)
        self.assertEqual(info["snapshot"]["last_updated_at"], 123456)
        self.assertEqual(
            info["snapshot"]["last_assistant_hash"],
            orca_relay.sha256_text("historic answer"),
        )
        self.assertFalse(info["snapshot"]["cursor_initialized"])  # 未设置 token env，未连 hub

        state = orca_relay.StateStore(os.path.join(self.tmp, "relay", "state.json")).read()
        ch_state = state["channels"]["chan-a"]
        self.assertEqual(ch_state["last_updated_at"], 123456)
        self.assertEqual(ch_state["pending_outbox"], [])
        self.assertFalse(ch_state["paused"])

        # list --json
        proc = run_cli(env, "list", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        listed = json.loads(proc.stdout)["channels"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["channel"], "chan-a")
        self.assertEqual(listed[0]["session"], f"orca_session_id:{CHAT_UUID}")

        # status --json（无 hub token 也能工作）
        proc = run_cli(env, "status", "chan-a", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        st = json.loads(proc.stdout)
        self.assertEqual(st["mode"], "prefix")
        self.assertIsNone(st["hub"])
        self.assertIsNotNone(st["hub_error"])

        # unbind
        proc = run_cli(env, "unbind", "chan-a")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertNotIn("chan-a", cfg["channels"])
        state = orca_relay.StateStore(os.path.join(self.tmp, "relay", "state.json")).read()
        self.assertNotIn("chan-a", state["channels"])
        proc = run_cli(env, "unbind", "chan-a")
        self.assertNotEqual(proc.returncode, 0)

    def test_bind_defaults_and_help(self):
        config_path = os.path.join(self.tmp, "relay", "config.json")
        env = _cli_env(self.tmp, self.mock_state, config_path=config_path)
        run_cli(env, "init", "--hub-url", "http://127.0.0.1:9", "--peer", "alice", "--token-env", "MY_RELAY_TOKEN")
        proc = run_cli(env, "bind", "chan-b", f"orca_session_id:{CHAT_UUID}")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        binding = cfg["channels"]["chan-b"]
        self.assertEqual(binding["mode"], "auto")
        self.assertEqual(binding["prefix"], ">>sync")
        self.assertEqual(binding["max_hops"], 0)  # 默认不限跳数

        proc = run_cli(env, "--help")
        self.assertEqual(proc.returncode, 0)
        for word in ("init", "bind", "unbind", "list", "pause", "resume", "status", "up"):
            self.assertIn(word, proc.stdout)


class TestRealOrcaContractRegressions(unittest.TestCase):
    """针对真实 orca CLI 契约实测问题的回归测试：

    - orca agent send 的 requestId 位于 result.receipt.requestId / result.mutation.requestId；
    - orca agent wait 的 status/outcome 语义与退出码 0/2/1（done+outcome!=success 仍退出 0）；
    - orca agent read 在生成中返回 state=working 时不得中继半截回复；
    - 新建 chat 首轮前不在 orca agent list 中，bind 需通过 orca agent read 兜底校验；
    - working 中的 Session 拒绝 bind（避免把绑定前的在途回复重放给对端）。
    """

    FRESH_CHAT = "eeeeeeee-5555-4555-8555-555555555555"
    FRESH_TERMINAL = "ffffffff-6666-4666-8666-666666666666"

    def setUp(self):
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = self.tmp_ctx.name

    def _mock_state(self, agents: list[dict]) -> str:
        path = os.path.join(self.tmp, "orca_state.json")
        orca_mock_lib.create_state_file(path, agents)
        return path

    def test_send_parses_real_receipt_request_id_and_replays(self):
        mock_state = self._mock_state([orca_mock_lib.make_agent(CHAT_UUID)])
        env = os.environ.copy()
        env["MOCK_ORCA_STATE"] = mock_state
        with mock.patch.dict(os.environ, env, clear=True):
            orca = orca_relay.OrcaClient(f"{shlex.quote(sys.executable)} {shlex.quote(MOCK_ORCA)}")
            # 首次发送不带 --retry-request（真实 CLI 的 --retry-request 只重放已存在的回执）
            first = orca.send(f"orca_session_id:{CHAT_UUID}", "[Peer Session] hi")
            self.assertEqual(first["request_id"], first["raw"]["result"]["receipt"]["requestId"])
            self.assertEqual(first["request_id"], first["raw"]["result"]["mutation"]["requestId"])
            self.assertFalse(first["replayed"])
            self.assertIn("receipt", first["raw"]["result"])
            self.assertNotIn("requestId", first["raw"]["result"])
            uuid.UUID(first["request_id"])
            # 真实契约：对未知 requestId 使用 --retry-request 只重放会拒绝且不发送
            unknown = str(uuid.uuid4())
            with self.assertRaises(orca_relay.OrcaError) as ctx:
                orca.send(f"orca_session_id:{CHAT_UUID}", "never sent", retry_request=unknown)
            self.assertEqual(ctx.exception.error_code, "retry_not_replayable")
            self.assertEqual(len(orca_mock_lib.get_agent(mock_state, CHAT_UUID)["entries"]), 1)
            # 用首次回执的 requestId 重放：同一 requestId，不重复入队
            replay = orca.send(
                f"orca_session_id:{CHAT_UUID}",
                "[Peer Session] hi",
                retry_request=first["request_id"],
            )
            self.assertEqual(replay["request_id"], first["request_id"])
            self.assertTrue(replay["replayed"])
            self.assertTrue(replay["raw"]["result"]["mutation"]["replayed"])
            self.assertEqual(len(orca_mock_lib.get_agent(mock_state, CHAT_UUID)["entries"]), 1)
        # 非 UUID 的 --retry-request 会被真实 CLI 拒绝，在本地提前报错
        with self.assertRaises(orca_relay.OrcaError):
            orca.send(f"orca_session_id:{CHAT_UUID}", "x", retry_request="not-a-uuid")

    def test_wait_classification_matches_real_cli(self):
        def res(exit_code, status, outcome=None, turn=None):
            result = {"requestId": "r", "status": status}
            if outcome is not None:
                result["outcome"] = outcome
            if turn is not None:
                result["turn"] = turn
            return {"exit_code": exit_code, "data": {"ok": True, "result": result}}

        status, outcome, _ = orca_relay.parse_wait_payload(
            res(0, "done", "success", "shared")
        )
        self.assertEqual((status, outcome), ("done", "success"))

        worker, _store, stub = self._make_worker()
        # timed_out(exit 2) 后继续轮询 -> done+success
        stub.wait_queue = [
            res(2, "timed_out"),
            res(0, "done", "success", "own"),
        ]
        got_status, _ = worker._wait_for_request("r")
        self.assertEqual(got_status, "done")
        self.assertEqual(len(stub.wait_calls), 2)

        # done + outcome=error：真实 CLI 仍退出 0，但不得当作成功回答
        stub.wait_queue = [res(0, "done", "error", "own")]
        got_status, _ = worker._wait_for_request("r")
        self.assertEqual(got_status, "terminal")

        # refused / unproven / fenced：exit 1 -> 终止态
        for st in ("refused", "unproven", "fenced"):
            stub.wait_queue = [res(1, st)]
            got_status, _ = worker._wait_for_request("r")
            self.assertEqual(got_status, "terminal", st)

    def _make_worker(self, poll_interval: float = 0.01):
        bind = orca_relay.validate_binding(
            "chan",
            {
                "session": f"orca_session_id:{CHAT_UUID}",
                "mode": "auto",
                "prefix": ">>sync",
                "max_hops": 0,
            },
        )
        store = orca_relay.StateStore(os.path.join(self.tmp, "state.json"))
        store.ensure_exists()
        store.set_channel(
            "chan",
            orca_relay.new_channel_state(
                bind, updated_at=100, assistant_hash="", applied_seq=0
            ),
        )
        stub = StubOrca()
        ctx = orca_relay.BridgeContext(
            {
                "peer": "alice",
                "hub_url": "http://127.0.0.1:1",
                "token_env": "TEST_RELAY_TOKEN",
            },
            state_store=store,
            orca=stub,
            poll_interval=poll_interval,
            wait_timeout=1.0,
            total_wait=5.0,
        )
        worker = orca_relay.ChannelWorker("chan", bind, ctx)
        worker._flush_pending = lambda: None
        return worker, store, stub

    def test_outbound_never_relays_partial_reply_while_read_working(self):
        worker, store, stub = self._make_worker()
        stub.agents = [
            {
                "orcaSessionId": CHAT_UUID,
                "kind": "chat",
                "state": "done",
                "updatedAt": 200,
                "lastAssistantMessage": "",
            }
        ]
        # list 已显示 done，但 read 仍报 working（半截文本）-> 绝不外发、不推进游标
        stub.read_queue = [
            {
                "state": "working",
                "entries": [
                    {"kind": "message", "role": "user", "text": "q"},
                    {"kind": "message", "role": "assistant", "text": "PARTIAL HALF"},
                ],
            }
        ]
        worker._poll_outbound()
        ch = store.read()["channels"]["chan"]
        self.assertEqual(ch["pending_outbox"], [])
        self.assertEqual(ch["last_updated_at"], 100)

        # 轮次稳定后读取最终回复并只入队一次
        stub.read_queue = [
            {
                "state": "done",
                "entries": [
                    {"kind": "message", "role": "user", "text": "q"},
                    {"kind": "message", "role": "assistant", "text": "FINAL ANSWER"},
                ],
            }
        ]
        worker._poll_outbound()
        worker._poll_outbound()
        ch = store.read()["channels"]["chan"]
        self.assertEqual(len(ch["pending_outbox"]), 1)
        self.assertEqual(ch["pending_outbox"][0]["body"], "FINAL ANSWER")
        self.assertEqual(ch["last_updated_at"], 200)

    def test_inbound_waits_for_read_stable_before_reply(self):
        worker, store, stub = self._make_worker(poll_interval=0.01)
        stub.agents = [
            {
                "orcaSessionId": CHAT_UUID,
                "kind": "chat",
                "state": "done",
                "updatedAt": 300,
                "lastAssistantMessage": "FINAL REPLY",
            }
        ]
        stub.wait_queue = [
            {
                "exit_code": 0,
                "data": {
                    "ok": True,
                    "result": {"requestId": "r", "status": "done", "outcome": "success"},
                },
            }
        ]
        stub.read_queue = [
            {
                "state": "working",
                "entries": [
                    {"kind": "message", "role": "user", "text": orca_relay.build_injection_payload("bob", "chan", "hi")},
                    {"kind": "message", "role": "assistant", "text": "PARTIAL"},
                ],
            },
            {
                "state": "done",
                "entries": [
                    {"kind": "message", "role": "user", "text": orca_relay.build_injection_payload("bob", "chan", "hi")},
                    {"kind": "message", "role": "assistant", "text": "FINAL REPLY"},
                ],
            },
        ]
        worker._handle_inbound(
            {"seq": 1, "author_peer": "bob", "body": "hi", "hop": 0}
        )
        ch = store.read()["channels"]["chan"]
        self.assertEqual(len(ch["pending_outbox"]), 1)
        self.assertEqual(ch["pending_outbox"][0]["body"], "FINAL REPLY")
        self.assertEqual(ch["pending_outbox"][0]["hop"], 1)
        self.assertEqual(ch["last_applied_seq"], 1)
        self.assertEqual(len(stub.wait_calls), 1)
        self.assertEqual(len(stub.send_calls), 1)
        # 首次注入不带 --retry-request，使用 CLI 回执的 requestId；完成后清理映射
        self.assertIsNone(stub.send_calls[0][2])
        self.assertEqual(ch["inject_requests"], {})

    def test_injection_retry_reuses_request_id_without_resending(self):
        worker, store, stub = self._make_worker()
        stub.agents = [
            {
                "orcaSessionId": CHAT_UUID,
                "kind": "chat",
                "state": "done",
                "updatedAt": 300,
                "lastAssistantMessage": "FINAL REPLY",
            }
        ]
        stub.wait_queue = [
            orca_relay.OrcaError("simulated wait timeout", error_code="runtime_timeout"),
            {
                "exit_code": 0,
                "data": {
                    "ok": True,
                    "result": {"requestId": stub_request_id(), "status": "done", "outcome": "success"},
                },
            },
        ]
        stub.read_queue = [
            {
                "state": "done",
                "entries": [
                    {"kind": "message", "role": "user", "text": orca_relay.build_injection_payload("bob", "chan", "hi")},
                    {"kind": "message", "role": "assistant", "text": "FINAL REPLY"},
                ],
            }
        ]
        worker._handle_inbound({"seq": 1, "author_peer": "bob", "body": "hi", "hop": 0})
        ch = store.read()["channels"]["chan"]
        self.assertEqual(ch["last_applied_seq"], 0)
        self.assertEqual(ch["pending_outbox"], [])
        self.assertEqual(len(stub.send_calls), 1)
        self.assertEqual(ch["inject_requests"]["1"]["request_id"], stub_request_id())

        # 重试同一 seq：不再 send，只复用已持久化的 requestId 继续 wait
        worker._handle_inbound({"seq": 1, "author_peer": "bob", "body": "hi", "hop": 0})
        ch = store.read()["channels"]["chan"]
        self.assertEqual(len(stub.send_calls), 1)
        self.assertEqual([c[0] for c in stub.wait_calls], [stub_request_id(), stub_request_id()])
        self.assertEqual(ch["last_applied_seq"], 1)
        self.assertEqual(ch["pending_outbox"][0]["body"], "FINAL REPLY")
        self.assertEqual(ch["inject_requests"], {})

    def test_send_uncertain_error_replays_with_hint_id_only(self):
        worker, _store, stub = self._make_worker()
        hint = "22222222-3333-4333-8333-444444444444"
        stub.send_fail_once = orca_relay.OrcaError(
            f"orca agent send 失败: The message may have been accepted. "
            f"Rerun the exact command with `--retry-request {hint}`; it only replays this send.",
            error_code="runtime_timeout",
            error_data={"requestId": hint},
        )
        sent = worker._send_injection("payload")
        self.assertEqual(sent["request_id"], hint)
        self.assertEqual(
            [(c[2],) for c in stub.send_calls], [(None,), (hint,)]
        )

    def test_inbound_persistent_working_keeps_cursor(self):
        worker, store, stub = self._make_worker(poll_interval=0.01)
        stub.agents = [
            {
                "orcaSessionId": CHAT_UUID,
                "kind": "chat",
                "state": "working",
                "updatedAt": 300,
                "lastAssistantMessage": "",
            }
        ]
        stub.wait_queue = [
            {
                "exit_code": 0,
                "data": {
                    "ok": True,
                    "result": {"requestId": "r", "status": "done", "outcome": "success"},
                },
            }
        ]
        stub.read_queue = [
            {
                "state": "working",
                "entries": [
                    {"kind": "message", "role": "user", "text": orca_relay.build_injection_payload("bob", "chan", "hi")},
                    {"kind": "message", "role": "assistant", "text": "PARTIAL"},
                ],
            }
        ]
        worker._handle_inbound(
            {"seq": 1, "author_peer": "bob", "body": "hi", "hop": 0}
        )
        ch = store.read()["channels"]["chan"]
        self.assertEqual(ch["pending_outbox"], [])
        self.assertEqual(ch["last_applied_seq"], 0)

    def test_inbound_non_success_outcome_skips_stale_reply(self):
        worker, store, stub = self._make_worker()
        stub.agents = [
            {
                "orcaSessionId": CHAT_UUID,
                "kind": "chat",
                "state": "done",
                "updatedAt": 300,
                "lastAssistantMessage": "STALE OLD REPLY",
            }
        ]
        stub.wait_queue = [
            {
                "exit_code": 0,
                "data": {
                    "ok": True,
                    "result": {"requestId": "r", "status": "done", "outcome": "error"},
                },
            }
        ]
        stub.read_queue = [
            {
                "state": "done",
                "entries": [
                    {"kind": "message", "role": "assistant", "text": "STALE OLD REPLY"}
                ],
            }
        ]
        worker._handle_inbound(
            {"seq": 1, "author_peer": "bob", "body": "hi", "hop": 0}
        )
        ch = store.read()["channels"]["chan"]
        self.assertEqual(ch["pending_outbox"], [])
        self.assertEqual(ch["last_applied_seq"], 1)
        self.assertEqual(ch["last_updated_at"], 300)

    def test_bind_falls_back_to_read_for_fresh_chat_and_rejects_working(self):
        mock_state = self._mock_state(
            [
                orca_mock_lib.make_agent(CHAT_UUID, last_assistant_message="listed"),
                orca_mock_lib.make_agent(
                    self.FRESH_CHAT,
                    kind="chat",
                    state="done",
                    hidden_from_list=True,
                    entries=[
                        {"kind": "message", "role": "assistant", "text": "hidden history"}
                    ],
                ),
                orca_mock_lib.make_agent(
                    self.FRESH_TERMINAL,
                    kind="terminal",
                    hidden_from_list=True,
                ),
                orca_mock_lib.make_agent(
                    "dddddddd-4444-4444-8444-444444444444",
                    kind="chat",
                    state="working",
                    hidden_from_list=True,
                ),
            ]
        )
        config_path = os.path.join(self.tmp, "relay", "config.json")
        env = _cli_env(self.tmp, mock_state, config_path=config_path)
        proc = run_cli(
            env,
            "init",
            "--hub-url",
            "http://127.0.0.1:9",
            "--peer",
            "alice",
            "--token-env",
            "MY_RELAY_TOKEN",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # 不在 agent list 中的新鲜 chat：通过 orca agent read 兜底绑定成功
        proc = run_cli(
            env,
            "bind",
            "chan-fresh",
            f"orca_session_id:{self.FRESH_CHAT}",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        info = json.loads(proc.stdout)
        self.assertFalse(info["snapshot"]["listed_in_agent_list"])
        self.assertEqual(info["snapshot"]["last_updated_at"], 0)
        # 绑定前历史回复已快照哈希，不会重放
        self.assertEqual(
            info["snapshot"]["last_assistant_hash"],
            orca_relay.sha256_text("hidden history"),
        )

        # 未在 list 中的 terminal 同样被拒绝
        proc = run_cli(
            env, "bind", "chan-term", f"orca_session_id:{self.FRESH_TERMINAL}"
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("terminal", proc.stderr)

        # 仍在 working 的 Session 拒绝绑定，避免重放绑定前的在途回复
        proc = run_cli(
            env,
            "bind",
            "chan-working",
            "orca_session_id:dddddddd-4444-4444-8444-444444444444",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("working", proc.stderr)


STUB_REQUEST_ID = "11111111-2222-4222-8222-333333333333"


def stub_request_id() -> str:
    return STUB_REQUEST_ID


class StubOrca:
    def __init__(self):
        self.agents: list[dict] = []
        self.read_queue: list[dict] = []
        self.wait_queue: list[dict] = []
        self.send_calls: list[tuple] = []
        self.wait_calls: list[tuple] = []
        self.send_fail_once: Exception | None = None

    def list_agents(self):
        return self.agents

    def read_session(self, session: str, limit: int = 100):
        if len(self.read_queue) > 1:
            return self.read_queue.pop(0)
        if self.read_queue:
            return self.read_queue[0]
        return {"state": "done", "entries": []}

    def send(self, session: str, text: str, retry_request: str | None = None):
        self.send_calls.append((session, text, retry_request))
        if self.send_fail_once is not None:
            err = self.send_fail_once
            self.send_fail_once = None
            raise err
        rid = retry_request or STUB_REQUEST_ID
        return {"request_id": rid, "raw": {}, "replayed": bool(retry_request)}

    def wait(self, request_id: str, timeout_sec: float = 600.0):
        self.wait_calls.append((request_id, timeout_sec))
        if not self.wait_queue:
            raise orca_relay.OrcaError("no scripted wait response")
        item = self.wait_queue.pop(0) if len(self.wait_queue) > 1 else self.wait_queue[0]
        if isinstance(item, Exception):
            raise item
        return item


if __name__ == "__main__":
    unittest.main()
