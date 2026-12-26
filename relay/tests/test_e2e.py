"""双 Peer 端到端互通测试。

真实本地 relay_hub.py 子进程 + 两个独立 orca_relay.py up 子进程 + mock orca CLI。
覆盖任务要求的 6 个场景：
1. 自由多轮往返自然收敛（含 wait exit 2 继续轮询）
2. 防回声去重
3. prefix 模式
4. >100 工具调用兜底 lastAssistantMessage（出站 + 入站）
5. terminal Session 绑定拒绝 + pause/resume 急停恢复
6. 可选 --max-hops > 0 安全阀
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
for p in (ROOT, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import orca_mock_lib  # noqa: E402
import orca_relay  # noqa: E402

HUB_SCRIPT = os.path.join(ROOT, "relay_hub.py")
RELAY_SCRIPT = os.path.join(ROOT, "orca_relay.py")
MOCK_ORCA = os.path.join(TESTS_DIR, "mock_orca.py")

UUID_A = "aaaaaaaa-1111-4111-8111-111111111111"
UUID_B = "bbbbbbbb-2222-4222-8222-222222222222"
UUID_TERMINAL = "cccccccc-3333-4333-8333-333333333333"
CHANNEL = "sync-demo"


def wait_until(predicate, timeout: float = 10.0, interval: float = 0.05, msg: str = "condition", debug=None):
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception as e:  # noqa: BLE001
            last_err = e
        time.sleep(interval)
    detail = f" (last error: {last_err})" if last_err else ""
    extra = ""
    if debug is not None:
        try:
            extra = "\n--- debug snapshot ---\n" + debug()
        except Exception:  # noqa: BLE001
            pass
    raise AssertionError(f"timed out waiting for {msg}{detail}{extra}")


class HubProcess:
    def __init__(self, root: str, tokens: dict[str, str]):
        self.dir = os.path.join(root, "hub")
        os.makedirs(self.dir, exist_ok=True)
        self.tokens_file = os.path.join(self.dir, "tokens.json")
        self.db_path = os.path.join(self.dir, "relay.db")
        self.port_file = os.path.join(self.dir, "hub.port")
        self.log_path = os.path.join(self.dir, "hub.log")
        relay_hub_atomic = orca_relay.atomic_write_text
        relay_hub_atomic(
            self.tokens_file,
            json.dumps({"tokens": {tok: peer for peer, tok in tokens.items()}}, ensure_ascii=False, indent=2)
            + "\n",
            0o600,
        )
        self.token_by_peer = dict(tokens)
        self.log_handle = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                HUB_SCRIPT,
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--db",
                self.db_path,
                "--tokens-file",
                self.tokens_file,
                "--port-file",
                self.port_file,
            ],
            stdout=self.log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
        port = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if os.path.exists(self.port_file):
                with open(self.port_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                if content:
                    port = int(content)
                    break
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        if port is None:
            self.stop()
            raise RuntimeError(f"hub 启动失败: {self.log_text()}")
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        wait_until(
            lambda: self._http("GET", "/health", timeout=1.0)[0] == 200,
            timeout=8.0,
            msg="hub /health",
            debug=self.log_text,
        )

    def _http(self, method: str, path: str, token: str | None = None, body=None, timeout: float = 10.0):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError:
                payload = {"raw": raw.decode("utf-8", "replace")}
            return e.code, payload

    def post_message(self, channel: str, client_msg_id: str, body: str, token: str, hop: int = 0):
        quoted = urllib.parse.quote(channel, safe="")
        return self._http(
            "POST",
            f"/channels/{quoted}/messages",
            token=token,
            body={"client_msg_id": client_msg_id, "body": body, "hop": hop},
        )

    def messages(self, channel: str = CHANNEL, token: str | None = None) -> list[dict]:
        quoted = urllib.parse.quote(channel, safe="")
        status, payload = self._http(
            "GET",
            f"/channels/{quoted}/messages?after_seq=0&wait=0&limit=500",
            token=token or self.token_by_peer["alice"],
        )
        if status != 200 or not payload.get("ok"):
            raise AssertionError(f"GET messages failed: {status} {payload}")
        return payload["messages"]

    def status(self, channel: str = CHANNEL, token: str | None = None) -> dict:
        quoted = urllib.parse.quote(channel, safe="")
        status, payload = self._http(
            "GET",
            f"/channels/{quoted}/status",
            token=token or self.token_by_peer["alice"],
        )
        if status != 200 or not payload.get("ok"):
            raise AssertionError(f"GET status failed: {status} {payload}")
        return payload

    def log_text(self) -> str:
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()[-4000:]
        except OSError:
            return ""

    def stop(self) -> None:
        proc = getattr(self, "proc", None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        handle = getattr(self, "log_handle", None)
        if handle is not None and not handle.closed:
            try:
                handle.close()
            except OSError:
                pass


class Peer:
    def __init__(
        self,
        root: str,
        name: str,
        peer_id: str,
        session_uuid: str,
        token: str,
        hub_url: str,
        terminal_uuid: str | None = None,
        initial_text: str = "historic reply before bind",
    ):
        self.name = name
        self.peer_id = peer_id
        self.session_uuid = session_uuid
        self.session = f"orca_session_id:{session_uuid}"
        self.token = token
        self.token_env = f"ORCA_RELAY_TOKEN_{peer_id.upper()}"
        self.hub_url = hub_url
        self.terminal_uuid = terminal_uuid

        self.dir = os.path.join(root, f"peer-{name}")
        os.makedirs(self.dir, exist_ok=True)
        self.config_path = os.path.join(self.dir, "config.json")
        self.state_path = os.path.join(self.dir, "state.json")
        self.orca_state = os.path.join(self.dir, "orca_state.json")
        self.log_path = os.path.join(self.dir, "bridge.log")

        agents = [
            orca_mock_lib.make_agent(
                session_uuid,
                kind="chat",
                state="done",
                updated_at=1000,
                last_assistant_message=initial_text,
                entries=[
                    {"kind": "message", "role": "user", "text": "old user message"},
                    {"kind": "message", "role": "assistant", "text": initial_text},
                ],
            )
        ]
        if terminal_uuid:
            agents.append(
                orca_mock_lib.make_agent(
                    terminal_uuid,
                    kind="terminal",
                    state="done",
                    updated_at=1000,
                    last_assistant_message="terminal text",
                    entries=[{"kind": "message", "role": "assistant", "text": "terminal text"}],
                )
            )
        orca_mock_lib.create_state_file(self.orca_state, agents)
        self.proc: subprocess.Popen | None = None
        self._log_handle = None

    # ----- 环境与 CLI -----

    def env(self) -> dict:
        env = os.environ.copy()
        env["HOME"] = self.dir
        env["XDG_CONFIG_HOME"] = os.path.join(self.dir, ".config")
        env["XDG_STATE_HOME"] = os.path.join(self.dir, ".state")
        env["ORCA_CLI_COMMAND"] = f"{shlex.quote(sys.executable)} {shlex.quote(MOCK_ORCA)}"
        env["MOCK_ORCA_STATE"] = self.orca_state
        env[self.token_env] = self.token
        env["ORCA_RELAY_CONFIG"] = self.config_path
        return env

    def cli(self, *args: str, check: bool = True, timeout: float = 30.0) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [sys.executable, RELAY_SCRIPT, "--config", self.config_path, *args],
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if check and proc.returncode != 0:
            raise AssertionError(
                f"peer {self.name} CLI failed: {args} rc={proc.returncode}\n"
                f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
            )
        return proc

    def init(self) -> None:
        self.cli(
            "init",
            "--hub-url",
            self.hub_url,
            "--peer",
            self.peer_id,
            "--token-env",
            self.token_env,
        )

    def bind(self, channel: str, *extra: str) -> None:
        self.cli("bind", channel, self.session, *extra)

    # ----- up 进程 -----

    def start_up(self, poll_interval: float = 0.1, wait_timeout: float = 5.0, total_wait: float = 15.0) -> None:
        self._log_handle = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                RELAY_SCRIPT,
                "--config",
                self.config_path,
                "up",
                "--poll-interval",
                str(poll_interval),
                "--wait-timeout",
                str(wait_timeout),
                "--total-wait",
                str(total_wait),
            ],
            env=self.env(),
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
        wait_until(
            lambda: "worker started" in self.log_text(),
            timeout=8.0,
            msg=f"peer {self.name} up worker started",
            debug=self.debug_text,
        )

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._log_handle is not None and not self._log_handle.closed:
            try:
                self._log_handle.close()
            except OSError:
                pass

    def log_text(self) -> str:
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def state(self) -> dict:
        with open(self.state_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def channel_state(self, channel: str = CHANNEL) -> dict:
        return self.state().get("channels", {}).get(channel, {})

    def debug_text(self) -> str:
        parts = [f"--- peer {self.name} bridge.log ---", self.log_text()[-3500:]]
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                parts.append(f"--- peer {self.name} state.json ---\n{f.read()[-2000:]}")
        except OSError:
            pass
        return "\n".join(parts)

    # ----- mock 状态快捷方法 -----

    def set_script(self, script: list) -> None:
        orca_mock_lib.set_script(self.orca_state, self.session_uuid, script)

    def human_turn(self, user_text: str, assistant_text: str | None = None, **kwargs) -> dict:
        return orca_mock_lib.human_turn(
            self.orca_state, self.session_uuid, user_text, assistant_text, **kwargs
        )

    def injections(self) -> list[str]:
        agent = orca_mock_lib.get_agent(self.orca_state, self.session_uuid)
        result = []
        for entry in agent.get("entries", []):
            if entry.get("kind") == "message" and entry.get("role") == "user":
                text = entry.get("text") or ""
                if text.startswith("[Peer Session ·"):
                    result.append(text)
        return result

    def send_calls(self) -> list[dict]:
        return orca_mock_lib.get_calls(self.orca_state, cmd="send", session_id=self.session_uuid)

    def requests(self) -> dict:
        return orca_mock_lib.get_request_states(self.orca_state)

    def agent(self) -> dict:
        return orca_mock_lib.get_agent(self.orca_state, self.session_uuid)


class E2EBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.token_a = "hub-token-alice-e2e-0123456789"
        self.token_b = "hub-token-bob-e2e-fedcba9876"
        self.hub = HubProcess(self.root, {"alice": self.token_a, "bob": self.token_b})
        self.addCleanup(self.hub.stop)
        self.peer_a = Peer(
            self.root,
            "alice",
            "alice",
            UUID_A,
            self.token_a,
            self.hub.url,
            terminal_uuid=UUID_TERMINAL,
        )
        self.peer_b = Peer(self.root, "bob", "bob", UUID_B, self.token_b, self.hub.url)
        self.addCleanup(self.peer_a.stop)
        self.addCleanup(self.peer_b.stop)

    def debug_snapshot(self) -> str:
        lines = []
        for peer in (self.peer_a, self.peer_b):
            lines.append(peer.debug_text())
        try:
            msgs = self.hub.messages()
            lines.append("--- hub messages ---\n" + json.dumps(msgs, ensure_ascii=False, indent=2))
            lines.append("--- hub log ---\n" + self.hub.log_text()[-2000:])
        except Exception as e:  # noqa: BLE001
            lines.append(f"hub snapshot error: {e}")
        return "\n".join(lines)

    def init_and_bind(self, peer: Peer, *bind_args: str) -> None:
        peer.init()
        peer.bind(CHANNEL, *bind_args)

    @staticmethod
    def read_with_mock_orca(peer: Peer) -> dict:
        proc = subprocess.run(
            [
                sys.executable,
                MOCK_ORCA,
                "agent",
                "read",
                peer.session,
                "--limit",
                "100",
                "--json",
            ],
            env=peer.env(),
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            raise AssertionError(f"mock orca read failed: {proc.stdout} {proc.stderr}")
        return json.loads(proc.stdout)["result"]

    def wait_messages(self, count: int, timeout: float = 12.0) -> list[dict]:
        wait_until(
            lambda: len(self.hub.messages()) >= count,
            timeout=timeout,
            msg=f"hub 至少 {count} 条消息",
            debug=self.debug_snapshot,
        )
        return self.hub.messages()

    def assert_no_more_messages(self, expected_count: int, settle: float = 0.8, expected_hint: str = "") -> None:
        time.sleep(settle)
        msgs = self.hub.messages()
        self.assertEqual(
            len(msgs),
            expected_count,
            f"期望稳定在 {expected_count} 条消息{('（' + expected_hint + '）') if expected_hint else ''}，"
            f"实际 {len(msgs)} 条: {[ (m['author_peer'], m['hop'], m['body']) for m in msgs ]}\n"
            + self.debug_snapshot(),
        )


class TestE2EScenarios(E2EBase):
    def test_scenario1_free_multi_turn_converges(self):
        # A: 人类发起 -> "A: ready to sync."
        # B 收到后自由追问（并模拟一次 wait exit 2 timed_out 后继续轮询）
        # A 收到追问后回答
        # B 收到回答后回复 NO_REPLY 自然收敛
        self.peer_b.set_script(
            [
                {"reply": "B follow-up: any details?", "timed_out_calls": 1},
                {"reply": "NO_REPLY"},
            ]
        )
        self.peer_a.set_script([{"reply": "A answer: yes, all good."}])
        self.init_and_bind(self.peer_a)
        self.init_and_bind(self.peer_b)
        self.peer_a.start_up()
        self.peer_b.start_up()

        self.peer_a.human_turn("Can we sync?", "A: ready to sync.")

        msgs = self.wait_messages(3)
        self.assert_no_more_messages(3, settle=1.0, expected_hint="NO_REPLY 收敛后不应继续增长")

        self.assertEqual(
            [(m["seq"], m["author_peer"], m["hop"], m["body"]) for m in msgs],
            [
                (1, "alice", 0, "A: ready to sync."),
                (2, "bob", 1, "B follow-up: any details?"),
                (3, "alice", 2, "A answer: yes, all good."),
            ],
        )
        self.assertEqual(msgs[0]["source_session"], f"orca_session_id:{UUID_A}")
        self.assertEqual(msgs[1]["source_session"], f"orca_session_id:{UUID_B}")
        self.assertEqual(msgs[2]["source_session"], f"orca_session_id:{UUID_A}")

        # 注入文本格式：来源头 + 自然收尾约定 + 原正文
        a_inj = self.peer_a.injections()
        b_inj = self.peer_b.injections()
        self.assertEqual(len(a_inj), 1)
        self.assertEqual(len(b_inj), 2)
        expected_header = f"[Peer Session · from=bob · channel={CHANNEL}]"
        self.assertTrue(a_inj[0].startswith(expected_header + "\n"))
        self.assertIn(orca_relay.INJECT_CLOSING_HINT, a_inj[0])
        self.assertTrue(a_inj[0].endswith("\n\nB follow-up: any details?"))
        self.assertTrue(b_inj[0].startswith(f"[Peer Session · from=alice · channel={CHANNEL}]\n"))
        self.assertTrue(b_inj[0].endswith("\n\nA: ready to sync."))
        self.assertTrue(b_inj[1].endswith("\n\nA answer: yes, all good."))

        # wait exit 2 后继续轮询直到 done：B 的第一个请求 wait_calls == 2
        b_reqs = sorted(self.peer_b.requests().values(), key=lambda r: r["sessionKey"] + r["text"])
        self.assertEqual(len(b_reqs), 2)
        first_b = next(r for r in b_reqs if "A: ready to sync." in r["text"])
        self.assertEqual(first_b["wait_calls"], 2)
        self.assertEqual(first_b["outcome"], "success")
        self.assertEqual(len(self.peer_a.requests()), 1)

        # 发送次数：A 注入 1 次 + NO_REPLY 不回传
        self.assertEqual(len(self.peer_a.send_calls()), 1)
        self.assertEqual(len(self.peer_b.send_calls()), 2)

    def test_scenario2_no_echo_duplicate(self):
        self.peer_a.set_script([{"reply": "NO_REPLY"}])
        self.peer_b.set_script([{"reply": "B reply unique payload"}])
        self.init_and_bind(self.peer_a)
        self.init_and_bind(self.peer_b)
        self.peer_a.start_up()
        self.peer_b.start_up()

        self.peer_a.human_turn("A asks something", "A original answer")
        msgs = self.wait_messages(2)
        self.assert_no_more_messages(2, settle=1.2, expected_hint="B 的回复只能以 hop=1 回传一次，不能作为人类消息回声重发")

        self.assertEqual(
            [(m["seq"], m["author_peer"], m["hop"], m["body"]) for m in msgs],
            [
                (1, "alice", 0, "A original answer"),
                (2, "bob", 1, "B reply unique payload"),
            ],
        )
        # 没有任何 bob 的 hop=0 消息（即没有把注入触发的回复误当人类消息外发）
        bob_msgs = [m for m in msgs if m["author_peer"] == "bob"]
        self.assertEqual(len(bob_msgs), 1)
        self.assertEqual(bob_msgs[0]["hop"], 1)
        # B 仅被注入 1 次，发送 1 次
        self.assertEqual(len(self.peer_b.send_calls()), 1)
        self.assertEqual(len(self.peer_b.injections()), 1)
        # A 收到 B 回复后注入 1 次并回 NO_REPLY
        self.assertEqual(len(self.peer_a.send_calls()), 1)
        self.assertEqual(len(self.peer_b.requests()), 1)
        self.assertEqual(len(self.peer_a.requests()), 1)

    def test_scenario3_prefix_mode(self):
        self.init_and_bind(self.peer_a, "--mode", "prefix", "--prefix", ">>sync")
        self.peer_a.start_up()

        # 普通对话不外发
        self.peer_a.human_turn("hello there", "plain answer should not leave")
        time.sleep(0.8)
        self.assertEqual(self.hub.messages(), [])

        # 最新 user 消息带 prefix -> 转发 assistant 回复
        self.peer_a.human_turn(">>sync please summarize", "summary text")
        msgs = self.wait_messages(1)
        self.assertEqual(msgs[0]["body"], "summary text")
        self.assertEqual(msgs[0]["hop"], 0)
        self.assert_no_more_messages(1, settle=0.5)

        # 最新 assistant 消息自身带 prefix -> 剥离前缀后转发
        self.peer_a.human_turn("another question", ">>sync prefixed reply")
        msgs = self.wait_messages(2)
        self.assertEqual(msgs[1]["body"], "prefixed reply")
        self.assertEqual(msgs[1]["hop"], 0)

        # 带 prefix 但回复是 NO_REPLY -> 忽略
        self.peer_a.human_turn(">>sync end", "NO_REPLY")
        self.assert_no_more_messages(2, settle=0.6, expected_hint="NO_REPLY 不应转发")

        self.assertEqual(
            [(m["author_peer"], m["hop"], m["body"]) for m in msgs],
            [("alice", 0, "summary text"), ("alice", 0, "prefixed reply")],
        )

    def test_scenario4a_outbound_tool_overflow_fallback(self):
        self.init_and_bind(self.peer_a)
        self.peer_a.start_up()

        # entries 中只有 user + 150 条 tool，无 assistant message；read --limit 100 全是 tool
        self.peer_a.human_turn(
            "run lots of tools",
            "fallback answer from lastAssistantMessage",
            include_assistant_entry=False,
            tool_entries=150,
        )
        read = self.read_with_mock_orca(self.peer_a)
        self.assertEqual(len(read["entries"]), 100)
        self.assertTrue(all(e.get("kind") == "tool" for e in read["entries"]))

        msgs = self.wait_messages(1)
        self.assertEqual(msgs[0]["body"], "fallback answer from lastAssistantMessage")
        self.assertEqual(msgs[0]["author_peer"], "alice")
        self.assertEqual(msgs[0]["hop"], 0)
        self.assert_no_more_messages(1, settle=0.5)

    def test_scenario4b_inbound_tool_overflow_fallback(self):
        # B 注入后的回复被 >100 条 tool 顶出 read 窗口，需回退 lastAssistantMessage
        self.peer_a.set_script([{"reply": "NO_REPLY"}])
        self.peer_b.set_script(
            [{"reply": "hidden behind tools reply", "tool_entries_after": 120}]
        )
        self.init_and_bind(self.peer_a)
        self.init_and_bind(self.peer_b)
        self.peer_a.start_up()
        self.peer_b.start_up()

        self.peer_a.human_turn("start", "A start reply")
        msgs = self.wait_messages(2)
        self.assert_no_more_messages(2, settle=0.8, expected_hint="入站兜底回复只应回传一次")

        self.assertEqual(
            [(m["seq"], m["author_peer"], m["hop"], m["body"]) for m in msgs],
            [
                (1, "alice", 0, "A start reply"),
                (2, "bob", 1, "hidden behind tools reply"),
            ],
        )
        # 验证 B 的 read 窗口确实全是 tool
        read = self.read_with_mock_orca(self.peer_b)
        self.assertTrue(all(e.get("kind") == "tool" for e in read["entries"]))
        self.assertEqual(len(read["entries"]), 100)

    def test_scenario5_terminal_rejected_and_pause_resume(self):
        # ---- terminal Session 绑定拒绝 ----
        self.peer_a.init()
        proc = self.peer_a.cli(
            "bind", CHANNEL, f"orca_session_id:{UUID_TERMINAL}", check=False
        )
        self.assertNotEqual(proc.returncode, 0, "terminal session 绑定应被拒绝")
        self.assertIn("terminal", proc.stderr)
        self.assertIn("chat", proc.stderr)
        with open(self.peer_a.config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["channels"], {})

        missing = "dddddddd-4444-4444-8444-444444444444"
        proc = self.peer_a.cli("bind", CHANNEL, f"orca_session_id:{missing}", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("未在本机", proc.stderr)

        # ---- 正常绑定 + pause/resume 急停恢复 ----
        self.peer_a.bind(CHANNEL)
        self.init_and_bind(self.peer_b)
        self.peer_a.set_script([{"reply": "NO_REPLY"}])
        self.peer_b.set_script([{"reply": "B after resume"}])
        self.peer_a.start_up()
        self.peer_b.start_up()

        # B 执行 pause：本地暂停 + hub 暂停
        self.peer_b.cli("pause", CHANNEL)
        self.assertTrue(self.hub.status()["paused"])
        self.assertTrue(self.peer_b.channel_state()["paused"])
        self.assertFalse(self.peer_a.channel_state()["paused"])

        # 暂停期间 A 产生新回复：A 进程不崩溃，消息留在 pending_outbox，hub 保持 0 条
        self.peer_a.human_turn("A during pause", "A reply during pause")
        time.sleep(0.8)
        self.assertEqual(self.hub.messages(), [])
        self.assertIsNone(self.peer_a.proc.poll(), "A up 进程在 hub 409 时不应崩溃")
        a_state = self.peer_a.channel_state()
        self.assertEqual(len(a_state["pending_outbox"]), 1)
        self.assertEqual(a_state["pending_outbox"][0]["body"], "A reply during pause")
        self.assertIn("暂停", self.peer_a.log_text())

        # 直接向暂停中的 hub 写消息 -> 409
        status, payload = self.hub.post_message(
            CHANNEL, "direct-while-paused", "nope", token=self.token_a
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "channel_paused")

        # B 执行 resume：hub 恢复 + 本地恢复；A 下次轮询刷出 pending 并送达 B
        self.peer_b.cli("resume", CHANNEL)
        self.assertFalse(self.hub.status()["paused"])
        self.assertFalse(self.peer_b.channel_state()["paused"])

        msgs = self.wait_messages(2, timeout=15.0)
        self.assert_no_more_messages(2, settle=0.9, expected_hint="resume 后应正常收敛为 2 条")
        self.assertEqual(
            [(m["seq"], m["author_peer"], m["hop"], m["body"]) for m in msgs],
            [
                (1, "alice", 0, "A reply during pause"),
                (2, "bob", 1, "B after resume"),
            ],
        )

        wait_until(
            lambda: self.peer_a.channel_state().get("last_applied_seq") == 2
            and self.peer_a.channel_state().get("pending_outbox") == [],
            timeout=8.0,
            msg="A 游标推进到 2 且待发队列清空",
            debug=self.debug_snapshot,
        )
        self.assertEqual(len(self.peer_a.send_calls()), 1)
        self.assertEqual(len(self.peer_b.send_calls()), 1)

        # status CLI 可读到一致状态
        proc = self.peer_a.cli("status", CHANNEL, "--json")
        info = json.loads(proc.stdout)
        self.assertEqual(info["last_applied_seq"], 2)
        self.assertEqual(info["pending_outbox"], 0)
        self.assertFalse(info["hub"]["paused"])
        self.assertEqual(info["hub"]["last_seq"], 2)

    def test_scenario6_max_hops_safety_valve(self):
        self.peer_a.set_script([{"reply": "A should never reply via injection"}])
        self.peer_b.set_script([{"reply": "B followup that would continue"}])
        self.init_and_bind(self.peer_a, "--max-hops", "1")
        self.init_and_bind(self.peer_b, "--max-hops", "1")
        self.peer_a.start_up()
        self.peer_b.start_up()

        self.peer_a.human_turn("start", "A start reply")

        # m0 hop0 -> B 注入(0 < 1) -> B 回传 m1 hop1；A 收到 hop1 >= max_hops=1 -> 跳过注入
        msgs = self.wait_messages(2)
        self.assert_no_more_messages(2, settle=1.0, expected_hint="A 达到 max_hops 后不应继续注入")
        self.assertEqual(
            [(m["seq"], m["author_peer"], m["hop"], m["body"]) for m in msgs],
            [
                (1, "alice", 0, "A start reply"),
                (2, "bob", 1, "B followup that would continue"),
            ],
        )

        wait_until(
            lambda: self.peer_a.channel_state().get("last_applied_seq") == 2
            and self.peer_b.channel_state().get("last_applied_seq") == 2,
            timeout=8.0,
            msg="A/B 游标均推进到 2（跳过消息也要推进）",
            debug=self.debug_snapshot,
        )
        # A 从未注入/调用 send，脚本未被消费；B 只注入 1 次
        self.assertEqual(len(self.peer_a.send_calls()), 0)
        self.assertEqual(len(self.peer_b.send_calls()), 1)
        self.assertEqual(len(self.peer_a.injections()), 0)
        self.assertEqual(len(self.peer_b.injections()), 1)
        self.assertEqual(len(self.peer_a.agent()["script"]), 1)
        self.assertEqual(len(self.peer_a.requests()), 0)
        self.assertEqual(len(self.peer_b.requests()), 1)
        self.assertIn("max_hops", self.peer_a.log_text())


    def test_scenario7_real_wait_contract_shared_and_non_success_outcome(self):
        # B 的注入轮次真实契约：status=done、turn=shared、outcome=success -> 正常回传
        # A 的注入轮次真实契约：status=done、outcome=error 但 CLI 仍 exit 0 -> 不得回传旧回复
        self.peer_b.set_script(
            [{"reply": "B shared reply", "turn": "shared", "outcome": "success"}]
        )
        self.peer_a.set_script([{"outcome": "error"}])
        self.init_and_bind(self.peer_a)
        self.init_and_bind(self.peer_b)
        self.peer_a.start_up()
        self.peer_b.start_up()

        self.peer_a.human_turn("start", "A start reply")

        msgs = self.wait_messages(2)
        self.assert_no_more_messages(2, settle=1.0, expected_hint="A 的 outcome=error 不应回传旧回复")
        self.assertEqual(
            [(m["seq"], m["author_peer"], m["hop"], m["body"]) for m in msgs],
            [
                (1, "alice", 0, "A start reply"),
                (2, "bob", 1, "B shared reply"),
            ],
        )
        wait_until(
            lambda: self.peer_a.channel_state().get("last_applied_seq") == 2
            and self.peer_a.channel_state().get("pending_outbox") == [],
            timeout=8.0,
            msg="A 在非成功 outcome 后推进游标且无待发",
            debug=self.debug_snapshot,
        )
        self.assertEqual(len(self.peer_a.send_calls()), 1)
        self.assertEqual(len(self.peer_b.send_calls()), 1)
        b_req = next(iter(self.peer_b.requests().values()))
        self.assertEqual(b_req["outcome"], "success")
        self.assertEqual(b_req["turn"], "shared")
        a_req = next(iter(self.peer_a.requests().values()))
        self.assertEqual(a_req["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
