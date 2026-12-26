"""Hub 单元测试：鉴权、幂等写入、长轮询实时唤醒、pause/resume、关闭唤醒、init-tokens。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import relay_hub  # noqa: E402

HUB_SCRIPT = os.path.join(ROOT, "relay_hub.py")
TOKEN_ALICE = "tok-alice-0123456789abcdef"
TOKEN_BOB = "tok-bob-fedcba9876543210"


def http_json(method: str, url: str, token: str | None = None, body=None, timeout: float = 15.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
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


class HubHttpTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tokens = {TOKEN_ALICE: "alice", TOKEN_BOB: "bob"}
        self.db_path = os.path.join(self.tmp.name, "relay.db")
        self.hub = relay_hub.RelayHub(self.db_path, self.tokens)
        self.server = relay_hub.RelayHubHTTPServer(("127.0.0.1", 0), self.hub)
        self.hub.server = self.server
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self._stop)

    def _stop(self):
        self.hub.close()
        self.thread.join(timeout=3.0)

    def post_message(self, channel, body, token=TOKEN_ALICE, **extra):
        payload = {"client_msg_id": extra.pop("client_msg_id", "cid-1"), "body": body}
        payload.update(extra)
        return http_json(
            "POST", f"{self.base_url}/channels/{channel}/messages", token=token, body=payload
        )


class TestHubAuthAndMessages(HubHttpTestBase):
    def test_health_no_auth_and_auth_rejection(self):
        status, payload = http_json("GET", f"{self.base_url}/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "ok")

        # 无 token
        status, payload = http_json("GET", f"{self.base_url}/channels/demo/status")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"], "unauthorized")

        # 错误 token
        status, payload = http_json(
            "GET", f"{self.base_url}/channels/demo/status", token="wrong-token"
        )
        self.assertEqual(status, 401)

        # 非 Bearer scheme
        req = urllib.request.Request(
            f"{self.base_url}/channels/demo/status", headers={"Authorization": f"Basic {TOKEN_ALICE}"}
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

    def test_author_peer_forced_from_token(self):
        status, payload = self.post_message(
            "demo", "hello", token=TOKEN_ALICE, author_peer="bob", source_session="orca_session_id:x", hop=0
        )
        self.assertEqual(status, 201, payload)
        self.assertFalse(payload["duplicated"])
        msg = payload["message"]
        self.assertEqual(msg["author_peer"], "alice")
        self.assertEqual(msg["channel"], "demo")
        self.assertEqual(msg["body"], "hello")
        self.assertEqual(msg["hop"], 0)
        self.assertEqual(msg["source_session"], "orca_session_id:x")

        # bob 发送则 author_peer=bob
        status, payload = self.post_message("demo", "hi", token=TOKEN_BOB, client_msg_id="cid-2")
        self.assertEqual(status, 201)
        self.assertEqual(payload["message"]["author_peer"], "bob")

    def test_idempotent_write(self):
        status, first = self.post_message("demo", "only once", client_msg_id="fixed-id")
        self.assertEqual(status, 201)
        seq = first["message"]["seq"]

        status, second = self.post_message("demo", "only once", client_msg_id="fixed-id")
        self.assertEqual(status, 200)
        self.assertTrue(second["duplicated"])
        self.assertEqual(second["message"]["seq"], seq)

        status, listing = http_json(
            "GET", f"{self.base_url}/channels/demo/messages?after_seq=0", token=TOKEN_ALICE
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["messages"]), 1)
        self.assertEqual(listing["latest_seq"], seq)

        # 同一 client_msg_id 不允许跨频道复用
        status, conflict = self.post_message("other", "only once", client_msg_id="fixed-id")
        self.assertEqual(status, 400)
        self.assertEqual(conflict["error"], "invalid_request")

    def test_invalid_payload_and_channel(self):
        status, payload = http_json(
            "POST",
            f"{self.base_url}/channels/demo/messages",
            token=TOKEN_ALICE,
            body={"client_msg_id": "", "body": "x"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_request")

        status, payload = http_json(
            "POST",
            f"{self.base_url}/channels/demo/messages",
            token=TOKEN_ALICE,
            body={"client_msg_id": "c", "body": ""},
        )
        self.assertEqual(status, 400)

        status, payload = self.post_message("bad*channel", "x")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_channel")

        status, payload = http_json(
            "GET", f"{self.base_url}/channels/demo/messages?after_seq=abc", token=TOKEN_ALICE
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_query")

    def test_long_poll_wakes_on_new_message(self):
        result = {}

        def waiter():
            started = time.monotonic()
            result["started"] = started
            try:
                result["resp"] = http_json(
                    "GET",
                    f"{self.base_url}/channels/live/messages?after_seq=0&wait=5",
                    token=TOKEN_BOB,
                    timeout=10.0,
                )
            except Exception as e:  # noqa: BLE001
                result["error"] = e
            result["elapsed"] = time.monotonic() - started

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.25)
        status, posted = self.post_message("live", "wake up", token=TOKEN_ALICE, client_msg_id="live-1")
        self.assertEqual(status, 201)
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive(), "long poll 未被新消息唤醒")
        self.assertNotIn("error", result)
        status, payload = result["resp"]
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["messages"]), 1)
        self.assertEqual(payload["messages"][0]["body"], "wake up")
        self.assertLess(result["elapsed"], 2.0)

    def test_long_poll_timeout_and_after_seq_filter(self):
        # 空频道，短 wait 应按时返回
        started = time.monotonic()
        status, payload = http_json(
            "GET", f"{self.base_url}/channels/empty/messages?after_seq=0&wait=0.3", token=TOKEN_ALICE
        )
        elapsed = time.monotonic() - started
        self.assertEqual(status, 200)
        self.assertEqual(payload["messages"], [])
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 2.0)

        # 已有消息：after_seq 过滤 + 立即返回
        for i in range(3):
            self.post_message("filter", f"m{i}", client_msg_id=f"filter-{i}")
        status, payload = http_json(
            "GET", f"{self.base_url}/channels/filter/messages?after_seq=2&wait=5", token=TOKEN_ALICE
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["seq"] for m in payload["messages"]], [3])
        self.assertEqual(payload["messages"][0]["body"], "m2")
        self.assertEqual(payload["latest_seq"], 3)

    def test_pause_and_resume(self):
        status, payload = http_json(
            "POST", f"{self.base_url}/channels/team/pause", token=TOKEN_ALICE
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["paused"])
        self.assertEqual(payload["channel"], "team")

        # paused 时拒绝新消息
        status, payload = self.post_message("team", "blocked", client_msg_id="p-1")
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "channel_paused")

        # paused 时拉取立即返回 paused=true 且不投递
        status, payload = http_json(
            "GET", f"{self.base_url}/channels/team/messages?after_seq=0&wait=5", token=TOKEN_ALICE
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["paused"])
        self.assertEqual(payload["messages"], [])

        # 已存在的消息在 paused 时也不投递，恢复后再投递
        status, payload = http_json(
            "POST", f"{self.base_url}/channels/team/resume", token=TOKEN_BOB
        )
        self.assertEqual(status, 200)
        self.assertFalse(payload["paused"])
        status, payload = self.post_message("team", "after resume", client_msg_id="p-2")
        self.assertEqual(status, 201)
        status, payload = http_json(
            "GET", f"{self.base_url}/channels/team/messages?after_seq=0&wait=0", token=TOKEN_ALICE
        )
        self.assertEqual(status, 200)
        self.assertFalse(payload["paused"])
        self.assertEqual([m["body"] for m in payload["messages"]], ["after resume"])

        # 已存在的 client_msg_id 在 paused 时幂等返回旧消息（不新增）
        http_json("POST", f"{self.base_url}/channels/team/pause", token=TOKEN_ALICE)
        status, payload = self.post_message("team", "after resume", client_msg_id="p-2")
        self.assertEqual(status, 200)
        self.assertTrue(payload["duplicated"])

        status, st = http_json("GET", f"{self.base_url}/channels/team/status", token=TOKEN_ALICE)
        self.assertEqual(status, 200)
        self.assertTrue(st["paused"])
        self.assertEqual(st["message_count"], 1)
        self.assertEqual(st["last_seq"], 1)

    def test_shutdown_wakes_long_poll_waiters(self):
        result = {}

        def waiter():
            try:
                result["resp"] = http_json(
                    "GET",
                    f"{self.base_url}/channels/never/messages?after_seq=0&wait=20",
                    token=TOKEN_ALICE,
                    timeout=15.0,
                )
            except Exception as e:  # noqa: BLE001
                result["error"] = e

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.3)
        started = time.monotonic()
        self.hub.close()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive(), "hub.close() 未唤醒长轮询等待者")
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertNotIn("error", result)
        status, payload = result["resp"]
        self.assertEqual(status, 200)
        self.assertEqual(payload["messages"], [])

    def test_list_limit(self):
        for i in range(5):
            self.post_message("page", f"m{i}", client_msg_id=f"page-{i}")
        status, payload = http_json(
            "GET", f"{self.base_url}/channels/page/messages?after_seq=0&limit=2", token=TOKEN_ALICE
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["body"] for m in payload["messages"]], ["m0", "m1"])
        status, payload = http_json(
            "GET", f"{self.base_url}/channels/page/messages?after_seq=2&limit=2", token=TOKEN_ALICE
        )
        self.assertEqual([m["body"] for m in payload["messages"]], ["m2", "m3"])


class TestHubCli(unittest.TestCase):
    def test_init_tokens_cli_permissions_and_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "tokens.json")
            proc = subprocess.run(
                [
                    sys.executable,
                    HUB_SCRIPT,
                    "init-tokens",
                    "--peer",
                    "alice",
                    "--peer",
                    "bob",
                    "--out",
                    out,
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(os.path.exists(out))
            mode = stat.S_IMODE(os.stat(out).st_mode)
            self.assertEqual(mode, 0o600)
            with open(out, "r", encoding="utf-8") as f:
                data = json.load(f)
            tokens = data["tokens"]
            self.assertEqual(sorted(tokens.values()), ["alice", "bob"])
            self.assertEqual(len(tokens), 2)
            for tok in tokens:
                self.assertGreaterEqual(len(tok), 32)

            loaded = relay_hub.load_tokens_file(out)
            self.assertEqual(loaded, tokens)

            # 不带 --force 拒绝覆盖
            proc2 = subprocess.run(
                [sys.executable, HUB_SCRIPT, "init-tokens", "--peers", "alice,bob", "--out", out],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc2.returncode, 0)
            self.assertIn("--force", proc2.stderr)

            # --force 重新生成
            proc3 = subprocess.run(
                [
                    sys.executable,
                    HUB_SCRIPT,
                    "init-tokens",
                    "--peers",
                    "alice,bob",
                    "--out",
                    out,
                    "--force",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc3.returncode, 0, proc3.stderr)
            with open(out, "r", encoding="utf-8") as f:
                data2 = json.load(f)
            self.assertNotEqual(set(data2["tokens"].keys()), set(tokens.keys()))

    def test_help_and_load_tokens_variants(self):
        proc = subprocess.run(
            [sys.executable, HUB_SCRIPT, "--help"], capture_output=True, text=True, timeout=20
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("init-tokens", proc.stdout)
        self.assertIn("serve", proc.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "flat.json")
            with open(p1, "w", encoding="utf-8") as f:
                json.dump({"token-a": "alice"}, f)
            self.assertEqual(relay_hub.load_tokens_file(p1), {"token-a": "alice"})

            p2 = os.path.join(tmp, "peers.json")
            with open(p2, "w", encoding="utf-8") as f:
                json.dump({"peers": {"alice": "tok-1"}}, f)
            self.assertEqual(relay_hub.load_tokens_file(p2), {"tok-1": "alice"})

    def test_serve_subprocess_and_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            tokens_file = os.path.join(tmp, "tokens.json")
            relay_hub._atomic_write_text(
                tokens_file,
                json.dumps({"tokens": {TOKEN_ALICE: "alice"}}),
                0o600,
            )
            port_file = os.path.join(tmp, "port.txt")
            db_path = os.path.join(tmp, "relay.db")
            proc = subprocess.Popen(
                [
                    sys.executable,
                    HUB_SCRIPT,
                    "serve",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--db",
                    db_path,
                    "--tokens-file",
                    tokens_file,
                    "--port-file",
                    port_file,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            try:
                deadline = time.monotonic() + 10
                port = None
                while time.monotonic() < deadline:
                    if os.path.exists(port_file):
                        with open(port_file, encoding="utf-8") as f:
                            content = f.read().strip()
                        if content:
                            port = int(content)
                            break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(port, "hub 未写出监听端口")
                base = f"http://127.0.0.1:{port}"
                status, payload = http_json("GET", f"{base}/health", timeout=5)
                self.assertEqual(status, 200)
                self.assertTrue(payload["ok"])
                self.assertTrue(os.path.exists(db_path))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
