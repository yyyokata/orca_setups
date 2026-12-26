"""断线恢复、消费边界、内存观测与 fake SSH 回归；仅临时目录/loopback。"""

from __future__ import annotations

import errno
import http.client
import io
import json
import os
import signal
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
for path in (ROOT, TESTS_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

import orca_relay
import relay_hub
import relay_runtime
import relay_tunnel
from test_bridge_unit import CHAT_UUID, StubOrca
from test_e2e import CHANNEL, Peer, UUID_A, UUID_B, wait_until
from test_hub import HubHttpTestBase, TOKEN_ALICE, TOKEN_BOB, http_json


class Clock:
    def __init__(self):
        self.now = 0.0
        self.wall = 1_700_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        self.wall += seconds


class ScriptedHub:
    def __init__(self, failures=()):
        self.failures = list(failures)
        self.polls = []
        self.posts = []
        self.messages = []
        self.latest = 5

    def get_messages(self, channel, after_seq, wait, limit):
        self.polls.append((channel, after_seq))
        if self.failures:
            raise self.failures.pop(0)
        return {"ok": True, "channel": channel, "messages": self.messages,
                "latest_seq": self.latest, "paused": False}

    def post_message(self, channel, client_msg_id, body, source_session=None, hop=0):
        self.posts.append((channel, client_msg_id, body))
        self.latest += 1
        return {"ok": True, "message": {"channel": channel, "client_msg_id": client_msg_id,
                "body": body, "author_peer": "alice", "seq": self.latest, "hop": hop},
                "duplicated": False}

    def status(self, channel):
        return {"ok": True, "channel": channel, "paused": False, "last_seq": self.latest,
                "message_count": self.latest}


class WorkerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="relay-hardening-worker-")
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.binding = orca_relay.validate_binding("chan", {"session": CHAT_UUID})
        self.store = orca_relay.StateStore(os.path.join(self.tmp.name, "state.json"))
        self.store.set_channel("chan", orca_relay.new_channel_state(
            self.binding, updated_at=100, applied_seq=5,
        ))
        self.orca = StubOrca()
        self.orca.agents = [{"orcaSessionId": CHAT_UUID, "kind": "chat", "state": "done",
                             "updatedAt": 100, "lastAssistantMessage": "NO_REPLY"}]
        self.orca.wait_queue = [{"exit_code": 0, "data": {"ok": True, "result": {
            "status": "done", "outcome": "success",
        }}}]
        self.ctx = orca_relay.BridgeContext(
            {"peer": "alice", "hub_url": "http://127.0.0.1:9", "token_env": "ISOLATED_TOKEN"},
            self.store, self.orca, 0.05, 1.0, 2.0, clock=self.clock,
        )
        self.hub = ScriptedHub()
        self.ctx.make_hub = lambda: self.hub
        self.worker = orca_relay.ChannelWorker("chan", self.binding, self.ctx)

    def state(self):
        return self.store.read()["channels"]["chan"]


class TestRecovery(WorkerTestBase):
    def test_transient_inheritance_wrapping_schedule_cap_and_one_recovery(self):
        failures = [
            http.client.RemoteDisconnected("remote closed"),
            urllib.error.URLError(http.client.RemoteDisconnected("wrapped closed")),
            ConnectionResetError("reset"), TimeoutError("timeout"),
            urllib.error.URLError(ConnectionResetError("wrapped reset")),
            urllib.error.URLError(TimeoutError("wrapped timeout")),
            orca_relay.HubHttpError(502, {"error": "bad_gateway"}),
            orca_relay.HubHttpError(429, {"error": "too_many_requests"}),
            urllib.error.URLError(OSError(errno.ENETUNREACH, "network unreachable")),
        ]
        self.hub.failures = list(failures)
        delays = [1, 2, 4, 8, 16, 30, 30, 30, 30]
        with self.assertLogs(self.worker._log, level="INFO") as logs:
            for error, delay in zip(failures, delays):
                with self.subTest(error=type(error).__name__, delay=delay):
                    self.worker.sync_once(0)
                    self.assertEqual(self.worker._retry.remaining(), delay)
                    self.assertEqual(self.state()["last_applied_seq"], 5)
                    calls = len(self.hub.polls)
                    self.worker.sync_once(0)
                    self.assertEqual(len(self.hub.polls), calls)
                    self.clock.advance(delay)
            self.worker.sync_once(0)
            self.worker.sync_once(0)
        self.assertEqual([seq for _, seq in self.hub.polls], [5] * 11)
        self.assertEqual(self.worker._retry.failures, 0)
        self.assertEqual(self.worker._retry.next_delay, 1)
        recovered = [line for line in logs.output if "hub 连接已恢复" in line]
        self.assertEqual(len(recovered), 1)
        self.assertIn("本机已确认入站游标=5", recovered[0])
        self.assertLess(len([line for line in logs.output if "瞬态失败，" in line]), len(failures))

    def test_capture_continues_during_backoff_and_flushes_in_original_order(self):
        self.hub.failures = [orca_relay.HubConnectionError("offline")]
        self.worker.sync_once(0)
        for timestamp, body in ((200, "queued first"), (300, "queued second")):
            self.orca.agents[0].update(updatedAt=timestamp, lastAssistantMessage=body)
            self.orca.read_queue = [{"state": "done", "entries": [
                {"kind": "message", "role": "user", "text": "human"},
                {"kind": "message", "role": "assistant", "text": body},
            ]}]
            self.worker.sync_once(0)
        pending = self.state()["pending_outbox"]
        identities = [entry["client_msg_id"] for entry in pending]
        self.assertEqual([entry["body"] for entry in pending], ["queued first", "queued second"])
        self.assertEqual(self.hub.posts, [])
        self.clock.advance(1)
        self.worker.sync_once(0)
        self.assertEqual([row[1] for row in self.hub.posts], identities)
        self.assertEqual(self.state()["pending_outbox"], [])

    def test_each_transient_keeps_thread_alive_and_stop_interrupts_backoff(self):
        errors = [http.client.RemoteDisconnected("closed"), urllib.error.URLError(TimeoutError()),
                  ConnectionResetError(), TimeoutError(), orca_relay.HubHttpError(502, {}),
                  orca_relay.HubHttpError(429, {})]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.hub.failures = [error]
                worker = orca_relay.ChannelWorker("chan", self.binding, self.ctx)
                self.addCleanup(worker.request_stop)
                worker.start()
                wait_until(lambda: self.state().get("runtime", {}).get("phase") == "retrying", timeout=2)
                self.assertTrue(worker.is_alive())
                started = time.monotonic()
                worker.request_stop()
                worker.join(timeout=1)
                self.assertFalse(worker.is_alive())
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertIsNone(worker.failure)

    def test_collector_local_failure_stops_channel_without_network_retry(self):
        with mock.patch.object(self.worker, "_poll_outbound", side_effect=OSError(errno.EIO, "local state failed")):
            self.worker.start()
            self.worker.join(timeout=2)
        self.assertFalse(self.worker.is_alive())
        self.assertFalse(self.worker._collector.is_alive())
        self.assertIn("local state failed", self.worker.failure)
        self.assertEqual(self.worker._retry.failures, 0)
        self.assertEqual(self.state()["last_applied_seq"], 5)
        self.assertEqual(self.state()["runtime"]["phase"], "failed")

    def test_nontransient_http_config_certificate_protocol_and_io_not_retried(self):
        errors = [orca_relay.HubHttpError(code, {"error": "permanent", "message": "original cause"})
                  for code in (400, 401, 403, 404, 409)]
        errors += [urllib.error.HTTPError("http://localhost", 401, "unauthorized", {}, io.BytesIO()),
                   urllib.error.URLError("unknown url type"),
                   urllib.error.URLError(ssl.SSLCertVerificationError("certificate rejected")),
                   urllib.error.URLError(PermissionError(errno.EACCES, "permission denied")),
                   orca_relay.ConfigError("bad config"), orca_relay.HubProtocolError("broken JSON"),
                   OSError(errno.EIO, "read failed")]
        for error in errors:
            with self.subTest(error=repr(error)):
                self.assertFalse(orca_relay.is_transient_hub_error(error))
        for code in (401, 403):
            with self.subTest(status=code):
                self.hub.failures = [orca_relay.HubHttpError(code, {"message": "original cause"})]
                worker = orca_relay.ChannelWorker("chan", self.binding, self.ctx)
                worker.start()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(worker._retry.failures, 0)
                self.assertIn(str(code), worker.failure)
                self.assertIn("original cause", self.state()["runtime"]["error"])
                self.assertEqual(self.state()["runtime"]["phase"], "failed")

    def test_batch_never_confirms_past_failed_first_delivery(self):
        self.hub.messages = [
            {"seq": 6, "channel": "chan", "author_peer": "bob", "body": "  first\n", "hop": 0},
            {"seq": 7, "channel": "chan", "author_peer": "alice", "body": "second", "hop": 0},
        ]
        self.hub.latest = 7
        self.orca.send_fail_once = orca_relay.OrcaError("session unavailable")
        self.worker.sync_once(0)
        self.assertEqual(self.state()["last_applied_seq"], 5)
        self.assertEqual(len(self.orca.send_calls), 1)
        self.worker.sync_once(0)
        self.assertEqual(self.state()["last_applied_seq"], 7)
        self.assertEqual(len(self.orca.send_calls), 2)
        self.assertTrue(self.orca.send_calls[1][1].endswith("\n\n  first\n"))
        self.assertEqual(self.hub.polls[-1][1], 5)
        self.assertEqual(self.state()["inject_requests"], {})

    def test_repeated_send_failure_and_unproven_wait_never_claim_delivery(self):
        message = {"seq": 6, "author_peer": "bob", "body": "retained", "hop": 0}
        for attempt in range(3):
            self.orca.send_fail_once = orca_relay.OrcaError("send rejected")
            if attempt == 2:
                with self.assertRaisesRegex(orca_relay.OrcaError, "保留 seq=6"):
                    self.worker._handle_inbound(message)
            else:
                self.worker._handle_inbound(message)
            self.assertEqual(self.state()["last_applied_seq"], 5)
        self.orca.wait_queue = [{"exit_code": 0, "data": {"ok": True, "result": {}}}]
        with self.assertRaisesRegex(orca_relay.OrcaError, "无可确认终态"):
            self.worker._handle_inbound(message)
        self.assertEqual(self.state()["last_applied_seq"], 5)
        self.assertIn("6", self.state()["inject_requests"])
        legacy_payload = orca_relay.build_injection_payload("bob", "chan", "incoming")
        self.store.mutate_channel("chan", lambda ch: ch["inject_requests"].update({
            "6": {"request_id": "legacy-receipt", "payload_hash": orca_relay.sha256_text(legacy_payload)},
        }))
        self.orca.wait_queue = [{"exit_code": 0, "data": {"ok": True, "result": {
            "status": "done", "outcome": "success",
        }}}]
        calls = len(self.orca.send_calls)
        self.worker._handle_inbound({"seq": 6, "author_peer": "bob", "body": "  incoming\n", "hop": 0})
        self.assertEqual(len(self.orca.send_calls), calls)
        self.assertEqual(self.orca.wait_calls[-1][0], "legacy-receipt")
        self.assertEqual(self.state()["last_applied_seq"], 6)

    def test_orca_reply_crossed_by_new_human_turn_is_not_echoed_as_hop(self):
        payload = orca_relay.build_injection_payload("bob", "chan", "incoming")
        self.orca.agents[0].update(updatedAt=200, lastAssistantMessage="HUMAN NEW")
        self.orca.read_queue = [{"state": "done", "entries": [
            {"kind": "message", "role": "user", "text": payload},
            {"kind": "message", "role": "assistant", "text": "NO_REPLY"},
            {"kind": "message", "role": "user", "text": "new local question"},
            {"kind": "message", "role": "assistant", "text": "HUMAN NEW"},
        ]}]
        with self.worker._session_lock:
            reply, _updated_at, stable = self.worker._read_latest_assistant(
                self.orca.agents[0], expected_payload=payload,
            )
        self.assertTrue(stable)
        self.assertEqual(reply, "NO_REPLY")
        self.assertEqual([(p["body"], p["hop"]) for p in self.state()["pending_outbox"]], [("HUMAN NEW", 0)])

    def test_state_io_failure_does_not_confirm_or_discard_inbound(self):
        message = {"seq": 6, "author_peer": "bob", "body": "incoming", "hop": 0}
        def fail_commit(mutator):
            raise OSError(errno.EIO, "persist failed")
        with mock.patch.object(self.worker, "_update_channel", side_effect=fail_commit):
            with self.assertRaises(OSError):
                self.worker._handle_inbound(message)
        self.assertEqual(self.state()["last_applied_seq"], 5)
        self.assertEqual(self.state()["inject_requests"], {})
        # 真实 CLI 已接受 send 与持久化 receipt 之间仍是已声明的固有窗口，不伪称 exactly once。
        self.assertEqual(len(self.orca.send_calls), 1)
        self.assertFalse(orca_relay.is_transient_hub_error(OSError(errno.EIO, "persist failed")))

        for broken in ({"pending_outbox": {}}, {"last_applied_seq": -1},
                       {"inject_requests": {"6": {"request_id": "already-sent"}}}):
            with self.subTest(broken=broken), self.assertRaises(orca_relay.ConfigError):
                orca_relay.normalize_channel_state(broken, self.binding)

    def test_transport_classifies_raw_errors_and_rejects_unproven_post_ack(self):
        client = orca_relay.HubClient("http://127.0.0.1:9", "fake-only", "alice")
        for error in (http.client.RemoteDisconnected("closed"),
                      urllib.error.URLError(ConnectionResetError("reset")), TimeoutError("timeout")):
            with self.subTest(error=type(error).__name__), mock.patch.object(client, "_open", side_effect=error):
                with self.assertRaises(orca_relay.HubConnectionError):
                    client.get_messages("chan")
        for code in (401, 403, 429, 502):
            error = urllib.error.HTTPError("http://localhost", code, "failure", {}, io.BytesIO(b'{}'))
            with self.subTest(code=code), mock.patch.object(client, "_open", side_effect=error):
                with self.assertRaises(orca_relay.HubHttpError) as got:
                    client.get_messages("chan")
                self.assertEqual(orca_relay.is_transient_hub_error(got.exception), code in (429, 502))
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        for raw in (b'not JSON', b'[]'):
            response.read.return_value = raw
            with mock.patch.object(client, "_open", return_value=response):
                with self.assertRaises(orca_relay.HubProtocolError):
                    client.get_messages("chan")
        entry = {"client_msg_id": "kept-id", "body": "unchanged", "hop": 0}
        self.store.mutate_channel("chan", lambda ch: ch["pending_outbox"].append(entry))
        self.ctx.make_hub = lambda: client
        with mock.patch.object(client, "_request", return_value=(201, {"ok": True})):
            with self.assertRaises(orca_relay.HubProtocolError):
                self.worker._flush_pending()
        self.assertEqual(self.state()["pending_outbox"], [entry])

    def test_stop_cancels_owned_orca_subprocess(self):
        script = os.path.join(self.tmp.name, "fake_orca_hold.py")
        marker = os.path.join(self.tmp.name, "child.pid")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write("import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
        stopped = threading.Event()
        client = orca_relay.OrcaClient(f"{sys.executable} {script} {marker}", stop_event=stopped)
        errors = []
        thread = threading.Thread(target=lambda: self._capture_error(client, errors))
        thread.start()
        wait_until(lambda: os.path.exists(marker), timeout=2)
        with open(marker, encoding="utf-8") as handle:
            pid = int(handle.read())
        stopped.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(errors)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    @staticmethod
    def _capture_error(client, errors):
        try:
            client.list_agents()
        except orca_relay.OrcaError as error:
            errors.append(error)


class TestUpIsolation(WorkerTestBase):
    def _run_up(self, all_failed=False):
        config = os.path.join(self.tmp.name, "config.json")
        bindings = {"bad": self.binding}
        if not all_failed:
            bindings["good"] = self.binding
        cfg = {"hub_url": "http://127.0.0.1:9", "peer": "alice",
               "token_env": "ISOLATED_TOKEN", "channels": bindings}
        orca_relay.save_config(config, cfg)
        for name in bindings:
            self.store.set_channel(name, orca_relay.new_channel_state(self.binding, updated_at=100))
            if name == "good":
                self.store.mutate_channel(name, lambda ch: ch["pending_outbox"].append({
                    "client_msg_id": "good-only", "body": "healthy outbound", "hop": 0,
                }))
        healthy = threading.Event()
        hub = self.hub
        received = threading.Event()
        healthy_message = {"seq": 1, "channel": "good", "author_peer": "alice", "body": "self", "hop": 0}
        def get_messages(channel, after_seq, wait, limit):
            if channel == "bad":
                raise orca_relay.HubHttpError(403, {"message": "channel forbidden"})
            healthy.set()
            if after_seq == 1:
                received.set()
            return {"ok": True, "messages": [healthy_message] if after_seq < 1 else []}
        hub.get_messages = get_messages
        args = orca_relay.build_parser().parse_args([
            "--config", config, "--state", self.store.path, "up", "--poll-interval", "0.05",
        ])
        result = []
        with mock.patch.dict(os.environ, {"ISOLATED_TOKEN": "fake-only"}), \
             mock.patch.object(orca_relay.BridgeContext, "make_hub", return_value=hub), \
             mock.patch.object(orca_relay.OrcaClient, "list_agents", return_value=self.orca.agents):
            thread = threading.Thread(target=lambda: result.append(orca_relay.cmd_up(args)))
            thread.start()
            if all_failed:
                thread.join(timeout=3)
                self.assertEqual(result, [1])
            else:
                self.assertTrue(healthy.wait(2))
                self.assertTrue(received.wait(2))
                self.assertEqual(self.store.read()["channels"]["good"]["pending_outbox"], [])
                self.assertEqual(hub.posts[0][1], "good-only")
                wait_until(lambda: self.store.read()["channels"]["bad"].get("runtime", {}).get("phase") == "failed", timeout=2)
                self.assertTrue(thread.is_alive())
                relay_runtime.ProcessLease.request_stop(self.store.path + ".up.pid")
                thread.join(timeout=2)
                self.assertEqual(result, [0])
            self.assertFalse(thread.is_alive())
        self.assertFalse(os.path.exists(self.store.path + ".up.pid"))
        self.assertFalse(any(t.name in ("relay-bad", "relay-good", "relay-stop-relay")
                             for t in threading.enumerate()))

    def test_one_permanent_failure_does_not_stop_healthy_channel_or_up(self):
        self._run_up()

    def test_all_channels_failed_exits_nonzero_instead_of_empty_daemon(self):
        self._run_up(all_failed=True)


class TestPeerObservation(HubHttpTestBase):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.hub._clock = self.clock
        self.hub._wall_clock = lambda: self.clock.wall

    def peer(self, name):
        return next(p for p in self.hub.status("demo")["peer_observation"]["peers"] if p["peer"] == name)

    def test_success_activity_unknown_auth_boundary_sixty_seconds_and_clock_rollback(self):
        self.assertEqual(self.peer("bob")["state"], "unknown")
        self.assertIsNone(self.peer("bob")["reported_after_seq"])
        for url, token in (("demo", "wrong"), ("bad*channel", TOKEN_ALICE)):
            status, _ = http_json("GET", f"{self.base_url}/channels/{url}/status", token)
            self.assertIn(status, (400, 401))
        self.assertEqual(self.peer("alice")["state"], "unknown")
        self.post_message("demo", "unchanged", client_msg_id="activity")
        self.assertEqual(self.peer("alice")["state"], "online")
        self.assertEqual(self.peer("alice")["last_post_seq"], 1)
        http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=0", TOKEN_BOB)
        self.assertEqual(self.peer("bob")["reported_after_seq"], 0)
        self.assertEqual(self.peer("bob")["last_returned_seq"], 1)
        self.assertEqual(self.peer("bob")["seq_gap"], 1)
        http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=1", TOKEN_BOB)
        self.assertEqual(self.peer("bob")["seq_gap"], 0)
        http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=0", TOKEN_BOB)
        self.assertEqual(self.peer("bob")["reported_after_seq"], 0)
        self.assertTrue(self.peer("bob")["cursor_regressed"])
        http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=1", TOKEN_BOB)
        self.assertFalse(self.peer("bob")["cursor_regressed"])
        self.assertIn("+00:00", self.peer("bob")["last_seen_at"])
        self.clock.advance(60)
        self.assertEqual(self.peer("bob")["state"], "online")
        self.clock.advance(0.1)
        self.clock.wall -= 10_000
        self.assertEqual(self.peer("bob")["state"], "offline")
        self.assertAlmostEqual(self.peer("bob")["offline_for_seconds"], 0.1)

    def test_concurrent_long_polls_stay_online_and_release_exactly(self):
        entered = [threading.Event(), threading.Event()]
        release = [threading.Event(), threading.Event()]
        guard = threading.Lock()
        count = 0
        original = self.hub.get_messages
        def held_poll(*args, **kwargs):
            nonlocal count
            with guard:
                index = count
                count += 1
            entered[index].set()
            release[index].wait(3)
            return original(*args, **kwargs)
        results = []
        def poll():
            results.append(http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=0", TOKEN_BOB))
        with mock.patch.object(self.hub, "get_messages", side_effect=held_poll):
            threads = [threading.Thread(target=poll) for _ in range(2)]
            for thread in threads:
                thread.start()
            try:
                self.assertTrue(all(event.wait(2) for event in entered))
                self.clock.advance(120)
                self.assertEqual(self.peer("bob")["active_polls"], 2)
                self.assertEqual(self.peer("bob")["state"], "online")
                release[0].set()
                wait_until(lambda: self.peer("bob")["active_polls"] == 1, timeout=2)
                self.clock.advance(120)
                self.assertEqual(self.peer("bob")["state"], "online")
            finally:
                for event in release:
                    event.set()
                for thread in threads:
                    thread.join(timeout=3)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(self.peer("bob")["active_polls"], 0)
        self.assertEqual(len(results), 2)
        self.assertEqual(self.peer("bob")["last_returned_seq"], None)
        self.assertIsNotNone(self.peer("bob")["last_poll_completed_at"])
        with mock.patch.object(self.hub, "get_messages", side_effect=OSError("injected DB failure")):
            with self.assertLogs(relay_hub.logger, level="ERROR"):
                status, _ = http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=0", TOKEN_BOB)
            self.assertEqual(status, 500)
        self.assertEqual(self.peer("bob")["active_polls"], 0)
        # 失败响应不更新成功活动，长轮询 finally 仍释放计数。
        previous_seen = self.peer("bob")["last_seen_at"]
        self.clock.advance(1)
        with mock.patch.object(self.hub, "_snapshot_for_poll", side_effect=OSError("failed before response")):
            with self.assertLogs(relay_hub.logger, level="ERROR"):
                status, _ = http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=0", TOKEN_BOB)
        self.assertEqual(status, 500)
        self.assertEqual(self.peer("bob")["last_seen_at"], previous_seen)
        self.assertEqual(self.peer("bob")["active_polls"], 0)
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.hub.observe_poll("demo", "bob", 0):
                raise RuntimeError("abort")
        self.assertEqual(self.peer("bob")["active_polls"], 0)

    def test_status_is_additive_and_progress_does_not_claim_session_delivery(self):
        self.post_message("demo", "A", client_msg_id="direction-a")
        http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=0", TOKEN_BOB)
        http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=1", TOKEN_BOB)
        self.post_message("demo", "B", token=TOKEN_BOB, client_msg_id="direction-b")
        http_json("GET", f"{self.base_url}/channels/demo/messages?after_seq=0", TOKEN_ALICE)
        status = self.hub.status("demo")
        directions = orca_relay.delivery_progress(status["peer_observation"])
        b_to_a = next(row for row in directions if row["from_peer"] == "bob")
        self.assertTrue(b_to_a["awaiting_cursor_report"])
        self.assertEqual(b_to_a["hub_last_returned_seq"], 2)
        self.assertEqual(b_to_a["unreported_message_count"], 1)
        self.assertEqual(next(p for p in status["peer_observation"]["peers"] if p["peer"] == "alice")["seq_gap"], 2)
        self.assertIn("不是", b_to_a["meaning"])
        for field in ("channel", "paused", "updated_at", "message_count", "last_seq"):
            self.assertIn(field, status)
        raw = json.dumps(status)
        self.assertNotIn(TOKEN_ALICE, raw)
        self.assertNotIn("body", raw)
        self.assertEqual(orca_relay.delivery_progress(None), [])
        self.assertIn("unknown", orca_relay.peer_progress_text({}, "alice"))


class TestSchemaCompatibility(unittest.TestCase):
    def test_old_database_schema_history_legacy_requests_and_observation_reset(self):
        old_schema = """
CREATE TABLE channels (channel TEXT PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL);
CREATE TABLE messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL,
client_msg_id TEXT NOT NULL UNIQUE, author_peer TEXT NOT NULL, source_session TEXT,
hop INTEGER NOT NULL DEFAULT 0, body TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX idx_messages_channel_seq ON messages(channel, seq);
"""
        with tempfile.TemporaryDirectory(prefix="relay-old-db-") as tmp:
            db = os.path.join(tmp, "relay.db")
            with sqlite3.connect(db) as conn:
                conn.executescript(old_schema)
                conn.execute("INSERT INTO channels VALUES('legacy', 0, 123.0)")
                conn.execute("INSERT INTO messages VALUES(17, 'legacy', 'historic-id', 'bob', NULL, 0, '  历史正文\n', 123.0)")
                before = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
            hub = relay_hub.RelayHub(db, {TOKEN_ALICE: "alice", TOKEN_BOB: "bob"})
            server = relay_hub.RelayHubHTTPServer(("127.0.0.1", 0), hub)
            hub.server = server
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, payload = http_json("GET", url + "/channels/legacy/messages?after_seq=0", TOKEN_ALICE)
                self.assertEqual(status, 200)
                self.assertEqual(payload["messages"][0]["body"], "  历史正文\n")
                status, posted = http_json("POST", url + "/channels/legacy/messages", TOKEN_ALICE,
                                          {"client_msg_id": "legacy-new", "body": "new"})
                self.assertEqual(status, 201)
                self.assertEqual(posted["message"]["seq"], 18)
            finally:
                hub.close()
                thread.join(timeout=2)
            restarted = relay_hub.RelayHub(db, hub.tokens)
            with sqlite3.connect(db) as conn:
                after = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
                messages = conn.execute("SELECT seq,client_msg_id,body FROM messages ORDER BY seq").fetchall()
            self.assertEqual(before, after)
            self.assertEqual(messages, [(17, "historic-id", "  历史正文\n"), (18, "legacy-new", "new")])
            observation = restarted.status("legacy")["peer_observation"]
            self.assertEqual([peer["state"] for peer in observation["peers"]], ["unknown", "unknown"])
            self.assertTrue(all(peer["reported_after_seq"] is None for peer in observation["peers"]))
            self.assertEqual(restarted.status("legacy")["last_seq"], 18)
            print("SCHEMA_COMPAT_RECEIPT " + json.dumps({
                "sqlite_master_equal": before == after, "schema_objects": before,
                "history_seq_ids": [[seq, cid] for seq, cid, _body in messages],
                "history_body_preserved": messages[0][2] == "  历史正文\n",
                "restart_peer_states": [peer["state"] for peer in observation["peers"]],
                "restart_peer_cursors": [peer["reported_after_seq"] for peer in observation["peers"]],
            }, ensure_ascii=False))
            restarted.close()


class FakeLease:
    def __init__(self):
        self.records = []

    def update(self, **fields):
        self.records.append(fields)


class FakeProcess:
    def __init__(self, pid, clock, lifetime):
        self.pid = pid
        self.clock = clock
        self.deadline = clock() + lifetime
        self.reaped = 0

    def poll(self):
        return 255 if self.clock() >= self.deadline else None

    def wait(self, timeout=None):
        self.reaped += 1
        return 255


class TestTunnel(unittest.TestCase):
    def test_default_argv_loopback_and_untrusted_arguments_never_shell(self):
        parser = orca_relay.build_parser()
        args = parser.parse_args(["tunnel", "run", "--ssh-host", "test-user@ssh-placeholder",
                                  "--jump-host", "jump-placeholder", "--identity-file", "~/placeholder-key"])
        argv = relay_tunnel.build_ssh_argv(args)
        for option in ("ServerAliveInterval=30", "ServerAliveCountMax=3", "ExitOnForwardFailure=yes", "BatchMode=yes"):
            self.assertIn(option, argv)
        self.assertIn("127.0.0.1:18765:127.0.0.1:18765", argv)
        self.assertNotIn("StrictHostKeyChecking=no", argv)
        for bad in ("-oProxyCommand=evil", "host;touch /tmp/evil", "host$(id)", "host\nother"):
            args.ssh_host = bad
            with self.assertRaises(ValueError):
                relay_tunnel.build_ssh_argv(args)
        args.ssh_host = "ssh-placeholder"
        args.local_host = "0.0.0.0"
        with self.assertRaisesRegex(ValueError, "loopback"):
            relay_tunnel.build_ssh_argv(args)

    def _supervisor(self, lifetimes, expected):
        clock = Clock()
        stopped = threading.Event()
        lease = FakeLease()
        children = []
        calls = []
        delays = []
        def popen(argv, **kwargs):
            calls.append((argv, kwargs))
            process = FakeProcess(10_000 + len(children), clock, lifetimes[len(children)])
            children.append(process)
            return process
        def wait(event, seconds):
            if seconds >= 0.5:
                delays.append(round(seconds, 6))
                if len(delays) == len(expected):
                    event.set()
                    return True
            clock.advance(seconds)
            return False
        with tempfile.TemporaryDirectory(prefix="relay-fake-ssh-") as tmp:
            with relay_tunnel.open_tunnel_log(os.path.join(tmp, "ssh.log")) as handle:
                supervisor = relay_tunnel.TunnelSupervisor(["fake-ssh"], stopped, lease, handle,
                                                          popen=popen, clock=clock, wait=wait,
                                                          reap=lambda child: child.wait())
                with self.assertLogs(relay_tunnel.logger, level="INFO") as logs:
                    self.assertEqual(supervisor.run(), 0)
        self.assertEqual(delays, expected)
        self.assertTrue(all(child.reaped == 1 for child in children))
        self.assertTrue(all(kwargs["start_new_session"] is True and "shell" not in kwargs for _, kwargs in calls))
        self.assertEqual(lease.records[-1], {"phase": "stopped", "child_pid": None})
        return logs.output

    def test_exponential_relaunch_cap_and_quick_exit_log_throttle(self):
        logs = self._supervisor([0] * 8, [1, 2, 4, 8, 16, 30, 30, 30])
        self.assertLess(len([line for line in logs if "child exited" in line]), 8)

    def test_stable_process_resets_schedule_and_reports_once(self):
        logs = self._supervisor([0, 0, 0, 65, 0], [1, 2, 4, 1, 2])
        self.assertEqual(len([line for line in logs if "重置重拉退避" in line]), 1)

    def test_stale_pid_stop_does_not_signal_unrelated_process_and_symlink_rejected(self):
        with tempfile.TemporaryDirectory(prefix="relay-pid-boundary-") as tmp:
            path = os.path.join(tmp, "tunnel.pid")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"supervisor_pid": os.getpid(), "instance_id": "stale", "kind": "tunnel"}, handle)
            with mock.patch("os.kill") as kill:
                self.assertEqual(relay_runtime.ProcessLease.request_stop(path)["state"], "stale")
                kill.assert_not_called()
            stop = threading.Event()
            with relay_runtime.ProcessLease(path, stop, kind="tunnel"):
                self.assertEqual(relay_runtime.ProcessLease.status(path)["state"], "running")
                with self.assertRaisesRegex(RuntimeError, "重复启动"):
                    with relay_runtime.ProcessLease(path, threading.Event(), kind="tunnel"):
                        pass
            outside = os.path.join(tmp, "outside.json")
            with open(outside, "w", encoding="utf-8") as handle:
                handle.write("{}")
            os.symlink(outside, path)
            with self.assertRaises(OSError):
                with relay_runtime.ProcessLease(path, threading.Event(), kind="tunnel"):
                    pass
            with open(outside, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "{}")

    def test_real_fake_ssh_child_duplicate_status_stop_and_backoff_signal(self):
        with tempfile.TemporaryDirectory(prefix="relay-ssh-process-") as tmp:
            fake = os.path.join(tmp, "fake ssh")
            with open(fake, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env python3\nimport os, sys, time\n"
                             "open(os.environ['FAKE_SSH_PID'], 'w').write(str(os.getpid()))\n"
                             "print('fake SSH diagnostic: test only', file=sys.stderr, flush=True)\n"
                             "if os.environ.get('FAKE_SSH_EXIT'): sys.exit(255)\n"
                             "time.sleep(60)\n")
            os.chmod(fake, 0o700)
            env = os.environ.copy()
            env.update(HOME=tmp, FAKE_SSH_PID=os.path.join(tmp, "child.pid"))
            pid_file = os.path.join(tmp, "supervisor.pid")
            command = [sys.executable, os.path.join(ROOT, "orca_relay.py"), "--config", os.path.join(tmp, "config.json"),
                       "tunnel", "run", "--ssh-host", "ssh-placeholder", "--ssh-command", fake, "--pid-file", pid_file]
            proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                wait_until(lambda: os.path.exists(env["FAKE_SSH_PID"]), timeout=3)
                with open(env["FAKE_SSH_PID"], encoding="utf-8") as handle:
                    child_pid = int(handle.read())
                status = relay_runtime.ProcessLease.status(pid_file)
                self.assertEqual(status["supervisor_pid"], proc.pid)
                self.assertEqual(status["child_pid"], child_pid)
                self.assertEqual(stat.S_IMODE(os.stat(status["log"]).st_mode), 0o600)
                duplicate = subprocess.run(command, env=env, capture_output=True, text=True, timeout=3)
                self.assertEqual(duplicate.returncode, 1)
                self.assertIn("重复启动", duplicate.stderr)
                relay_runtime.ProcessLease.request_stop(pid_file)
                stdout, stderr = proc.communicate(timeout=3)
                self.assertEqual(proc.returncode, 0, stdout + stderr)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.communicate(timeout=3)
            env["FAKE_SSH_EXIT"] = "1"
            proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                wait_until(lambda: relay_runtime.ProcessLease.status(pid_file).get("phase") == "backoff", timeout=3)
                started = time.monotonic()
                proc.send_signal(signal.SIGINT)
                stdout, stderr = proc.communicate(timeout=3)
                self.assertEqual(proc.returncode, 0, stdout + stderr)
                self.assertLess(time.monotonic() - started, 1)
                self.assertIn("255", stderr)
                self.assertIn("fake SSH diagnostic", stderr)
                self.assertFalse(os.path.exists(pid_file))
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.communicate(timeout=3)


class ControlledHandler(relay_hub.HubRequestHandler):
    def _disconnect(self):
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.connection.close()

    def _dispatch(self, method):
        if self._authenticate(self.server.hub) == "alice" and self.server.block_a.is_set():
            self._disconnect()
            return
        super()._dispatch(method)

    def _send_json(self, status, payload, extra_headers=None):
        if (self.command == "POST" and status == 201 and self.server.drop_a.is_set()
                and payload.get("message", {}).get("author_peer") == "alice"):
            self.server.drop_a.clear()
            self.server.block_a.set()
            self.server.accepted_then_dropped.set()
            self._disconnect()
            return False
        return super()._send_json(status, payload, extra_headers)


class RestartableHub:
    def __init__(self, root):
        self.db = os.path.join(root, "relay.db")
        self.tokens = {"fake-token-a": "alice", "fake-token-b": "bob"}
        self.port = 0
        self.block_a = threading.Event()
        self.drop_a = threading.Event()
        self.accepted_then_dropped = threading.Event()
        self.start()

    def start(self):
        self.hub = relay_hub.RelayHub(self.db, self.tokens)
        self.server = relay_hub.RelayHubHTTPServer(("127.0.0.1", self.port), self.hub)
        self.server.RequestHandlerClass = ControlledHandler
        self.server.block_a = self.block_a
        self.server.drop_a = self.drop_a
        self.server.accepted_then_dropped = self.accepted_then_dropped
        self.hub.server = self.server
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.start()

    def stop(self):
        self.hub.close()
        self.thread.join(timeout=3)
        if self.thread.is_alive():
            raise AssertionError("loopback hub thread 未回收")

    def messages(self):
        return self.hub.get_messages(CHANNEL, limit=500)["messages"]


class TestRecoveryE2E(unittest.TestCase):
    def test_loopback_loss_restart_outbox_idempotency_and_bidirectional_crossing(self):
        with tempfile.TemporaryDirectory(prefix="relay-loopback-recovery-") as tmp:
            hub = RestartableHub(tmp)
            peers = [Peer(tmp, "alice", "alice", UUID_A, "fake-token-a", hub.url),
                     Peer(tmp, "bob", "bob", UUID_B, "fake-token-b", hub.url)]
            a, b = peers
            try:
                for peer in peers:
                    peer.set_script([{"reply": "NO_REPLY"}] * 8)
                    peer.init()
                    peer.bind(CHANNEL)
                    peer.start_up(poll_interval=0.05)
                b.human_turn("initial", "B baseline")
                wait_until(lambda: a.channel_state()["last_applied_seq"] == 1, timeout=5)
                hub.drop_a.set()
                a.human_turn("drop response", "A accepted response lost")
                self.assertTrue(hub.accepted_then_dropped.wait(5))
                wait_until(lambda: len(a.channel_state()["pending_outbox"]) == 1, timeout=3)
                pending_id = a.channel_state()["pending_outbox"][0]["client_msg_id"]
                self.assertEqual(len([m for m in hub.messages() if m["client_msg_id"] == pending_id]), 1)
                self.assertIsNone(a.proc.poll())
                a.human_turn("during outage", "A queued during outage")
                wait_until(lambda: len(a.channel_state()["pending_outbox"]) == 2, timeout=3)
                identities = [p["client_msg_id"] for p in a.channel_state()["pending_outbox"]]
                wait_until(lambda: len(b.injections()) == 1
                           and b.channel_state()["last_applied_seq"] == 2
                           and all(r.get("resolved") for r in b.requests().values()), timeout=5)
                self.assertIsNone(b.proc.poll())
                b.human_turn("remote during A outage", "B inbound during outage")
                wait_until(lambda: len(hub.messages()) == 3, timeout=5)
                before = hub.hub.status(CHANNEL)
                outage_alice = next(p for p in before["peer_observation"]["peers"] if p["peer"] == "alice")
                outage_bob = next(p for p in before["peer_observation"]["peers"] if p["peer"] == "bob")
                rows = orca_relay.delivery_progress(before["peer_observation"])
                self.assertTrue(next(row for row in rows if row["from_peer"] == "bob")["awaiting_cursor_report"])
                pending_summary = orca_relay.pending_outbox_summary(a.channel_state()["pending_outbox"])
                self.assertEqual(pending_summary["count"], 2)
                self.assertIn("可能已被 hub 写入", pending_summary["meaning"])
                self.assertEqual(a.channel_state()["last_applied_seq"], 1)
                with sqlite3.connect(hub.db) as conn:
                    schema_before = conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
                hub.stop()
                # 真正停止监听再在同一 loopback 端口/旧 DB 重启，不是单函数 mock。
                hub.start()
                restarted = hub.hub.status(CHANNEL)
                self.assertEqual(restarted["last_seq"], 3)
                # alice 仍被阻断，重启不能伪造其已同步的 cursor。
                alice = next(p for p in restarted["peer_observation"]["peers"] if p["peer"] == "alice")
                self.assertEqual(alice["state"], "unknown")
                self.assertIsNone(alice["reported_after_seq"])
                hub.block_a.clear()
                wait_until(lambda: len(hub.messages()) == 4
                           and all(p.channel_state()["last_applied_seq"] == 4
                                   and not p.channel_state()["pending_outbox"] for p in peers), timeout=10)
                messages = hub.messages()
                self.assertEqual([m["body"] for m in messages], ["B baseline", "A accepted response lost",
                                                                "B inbound during outage", "A queued during outage"])
                self.assertEqual([m["client_msg_id"] for m in messages if m["author_peer"] == "alice"], identities)
                self.assertIn("duplicated=True", a.log_text())
                self.assertEqual(a.log_text().count("hub 连接已恢复"), 1)
                self.assertEqual(len(a.injections()), 2)
                self.assertEqual(len(b.injections()), 2)
                barrier = threading.Barrier(2)
                def crossing(peer, body):
                    barrier.wait(timeout=2)
                    peer.human_turn("simultaneous", body)
                threads = [threading.Thread(target=crossing, args=(a, "CROSS A")),
                           threading.Thread(target=crossing, args=(b, "CROSS B"))]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=3)
                wait_until(lambda: len(hub.messages()) == 6
                           and all(p.channel_state()["last_applied_seq"] == 6
                                   and not p.channel_state()["pending_outbox"] for p in peers), timeout=8)
                wait_until(lambda: all(p["reported_after_seq"] == 6
                                       for p in hub.hub.status(CHANNEL)["peer_observation"]["peers"]), timeout=3)
                messages = hub.messages()
                self.assertEqual([m["seq"] for m in messages], list(range(1, 7)))
                self.assertEqual(len({m["client_msg_id"] for m in messages}), 6)
                self.assertCountEqual([m["body"] for m in messages[-2:]], ["CROSS A", "CROSS B"])
                self.assertTrue(all(m["hop"] == 0 for m in messages),
                                [(m["seq"], m["author_peer"], m["body"], m["hop"]) for m in messages])
                self.assertEqual(len(a.injections()), 3)
                self.assertEqual(len(b.injections()), 3)
                info = json.loads(a.cli("status", CHANNEL, "--json").stdout)
                self.assertEqual(info["pending_confirmation"]["count"], 0)
                self.assertTrue(all(row["awaiting_cursor_report"] is False for row in info["hub"]["directions"]))
                human = a.cli("status", CHANNEL).stdout
                self.assertIn("本机待确认发送", human)
                self.assertIn("双向进度", human)
                self.assertIn("不是 session", human)
                print("LOOPBACK_RECOVERY_RECEIPT " + json.dumps({
                    "real_http_hub": True, "relay_subprocesses": 2, "same_port_old_db_restart": True,
                    "outage_latest_seq": before["last_seq"],
                    "outage_pending_ids": identities,
                    "accepted_before_response_loss_id": pending_id,
                    "outage_alice_reported_after_seq": outage_alice["reported_after_seq"],
                    "outage_bob_reported_after_seq": outage_bob["reported_after_seq"],
                    "restarted_alice_state_before_unblock": alice["state"],
                    "restarted_alice_cursor_before_unblock": alice["reported_after_seq"],
                    "final_messages": [{key: m[key] for key in ("seq", "author_peer", "client_msg_id", "hop")} for m in messages],
                    "final_peer_observation": info["hub"]["peer_observation"],
                    "final_directions": info["hub"]["directions"],
                    "injection_counts": [len(a.injections()), len(b.injections())],
                    "recovery_info_count": a.log_text().count("hub 连接已恢复"),
                    "client_ack_duplicated_true": "duplicated=True" in a.log_text(),
                    "selected_bridge_log": [line for line in a.log_text().splitlines() if any(
                        key in line for key in ("瞬态失败", "连接已恢复", "duplicated=True"))],
                }, ensure_ascii=False))
                with sqlite3.connect(hub.db) as conn:
                    schema_after = conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
                self.assertEqual(schema_before, schema_after)
                time.sleep(0.25)
                self.assertEqual(len(hub.messages()), 6)
            finally:
                for peer in peers:
                    peer.stop()
                hub.stop()
            self.assertTrue(all(peer.proc.returncode == 0 for peer in peers))
            self.assertFalse(any(t.name.startswith("relay-") for t in threading.enumerate()))

    def test_outbound_capture_and_stop_during_blocked_real_loopback_http(self):
        with tempfile.TemporaryDirectory(prefix="relay-cancel-http-") as tmp:
            hub = RestartableHub(tmp)
            entered, release = threading.Event(), threading.Event()
            original_poll = hub.hub.get_messages
            def held_poll(*args, **kwargs):
                entered.set()
                if not release.wait(10):
                    raise AssertionError("受控 HTTP 请求未被测试释放")
                return original_poll(*args, **kwargs)
            hub.hub.get_messages = held_poll
            binding = orca_relay.validate_binding(CHANNEL, {"session": UUID_A})
            store = orca_relay.StateStore(os.path.join(tmp, "state.json"))
            store.set_channel(CHANNEL, orca_relay.new_channel_state(binding, updated_at=100))
            orca = StubOrca()
            orca.agents = [{"orcaSessionId": UUID_A, "kind": "chat", "state": "done",
                            "updatedAt": 100, "lastAssistantMessage": "NO_REPLY"}]
            ctx = orca_relay.BridgeContext(
                {"peer": "alice", "hub_url": hub.url, "token_env": "CANCEL_HTTP_TOKEN"},
                store, orca, 0.05, 1, 2,
            )
            worker = orca_relay.ChannelWorker(CHANNEL, binding, ctx)
            with mock.patch.dict(os.environ, {"CANCEL_HTTP_TOKEN": "fake-token-a"}):
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    for index, body in enumerate(("captured while HTTP held", "next local turn"), 1):
                        with worker._session_lock:
                            orca.agents[0].update(updatedAt=100 + index, lastAssistantMessage=body)
                            orca.read_queue = [{"state": "done", "entries": [
                                {"kind": "message", "role": "user", "text": "isolated human"},
                                {"kind": "message", "role": "assistant", "text": body},
                            ]}]
                        wait_until(lambda: len(store.read()["channels"][CHANNEL]["pending_outbox"]) == index,
                                   timeout=2)
                    state = store.read()["channels"][CHANNEL]
                    pending = state["pending_outbox"]
                    self.assertEqual([p["body"] for p in pending], ["captured while HTTP held", "next local turn"])
                    self.assertEqual(len({p["client_msg_id"] for p in pending}), 2)
                    observed = next(p for p in hub.hub.status(CHANNEL)["peer_observation"]["peers"]
                                    if p["peer"] == "alice")
                    self.assertEqual(observed["active_polls"], 1)
                    self.assertIsNone(observed["last_poll_completed_at"])
                    self.assertEqual(state["last_applied_seq"], 0)
                    self.assertEqual(original_poll(CHANNEL)["messages"], [])
                    self.assertTrue(worker.is_alive())
                    self.assertEqual(worker._retry.failures, 0)
                    started = time.monotonic()
                    worker.request_stop()
                    worker.join(timeout=2)
                    stop_seconds = time.monotonic() - started
                    self.assertFalse(worker.is_alive())
                    self.assertFalse(worker._collector.is_alive())
                    self.assertIsNone(worker.failure)
                    self.assertLess(stop_seconds, 1)
                    self.assertEqual(store.read()["channels"][CHANNEL]["pending_outbox"], pending)
                    print("BLOCKED_HTTP_CAPTURE_RECEIPT " + json.dumps({
                        "real_http_request_held": True, "active_polls_before_stop": observed["active_polls"],
                        "completed_poll_before_stop": observed["last_poll_completed_at"],
                        "pending_ids_before_http_return": [p["client_msg_id"] for p in pending],
                        "last_applied_seq": state["last_applied_seq"], "hub_message_count": 0,
                        "stop_seconds": stop_seconds, "worker_reaped": True, "collector_reaped": True,
                    }))
                finally:
                    worker.request_stop()
                    worker.join(timeout=2)
                    release.set()
                    hub.stop()
                wait_until(lambda: sum(p["active_polls"] for p in
                                       hub.hub.status(CHANNEL)["peer_observation"]["peers"]) == 0, timeout=2)
                self.assertFalse(any(t.name.startswith("relay-") for t in threading.enumerate()))

    def test_signals_stop_relay_during_backoff_without_losing_pending(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum=signum), tempfile.TemporaryDirectory(prefix="relay-signal-backoff-") as tmp:
                hub = RestartableHub(tmp)
                peer = Peer(tmp, "alice", "alice", UUID_A, "fake-token-a", hub.url)
                try:
                    peer.init()
                    peer.bind(CHANNEL)
                    hub.block_a.set()
                    peer.start_up(poll_interval=0.05)
                    peer.human_turn("offline turn", "retained on user stop")
                    wait_until(lambda: peer.channel_state().get("runtime", {}).get("phase") == "retrying"
                               and len(peer.channel_state()["pending_outbox"]) == 1, timeout=3)
                    identity = peer.channel_state()["pending_outbox"][0]["client_msg_id"]
                    started = time.monotonic()
                    peer.proc.send_signal(signum)
                    peer.proc.wait(timeout=3)
                    self.assertEqual(peer.proc.returncode, 0, peer.log_text())
                    self.assertLess(time.monotonic() - started, 1.5)
                    self.assertEqual(peer.channel_state()["last_applied_seq"], 0)
                    self.assertEqual(peer.channel_state()["pending_outbox"][0]["client_msg_id"], identity)
                    self.assertEqual(peer.channel_state()["runtime"]["phase"], "stopped")
                    self.assertFalse(os.path.exists(peer.state_path + ".up.pid"))
                finally:
                    peer.stop()
                    hub.stop()

    def test_status_old_hub_and_no_peer_cursor_remains_unknown(self):
        with tempfile.TemporaryDirectory(prefix="relay-status-legacy-") as tmp:
            binding = orca_relay.validate_binding("old", {"session": CHAT_UUID})
            cfg = {"peer": "alice", "hub_url": "http://127.0.0.1:9", "token_env": "ISOLATED_TOKEN",
                   "channels": {"old": binding}}
            store = orca_relay.StateStore(os.path.join(tmp, "state.json"))
            state = orca_relay.new_channel_state(binding)
            state["pending_outbox"] = [{"client_msg_id": "out-retained", "body": "do not print body"}]
            store.set_channel("old", state)
            hub = mock.Mock()
            hub.status.return_value = {"paused": False, "message_count": 1, "last_seq": 7}
            with mock.patch.object(orca_relay.HubClient, "from_config", return_value=hub):
                info = orca_relay._collect_status(cfg, store, "old")
            self.assertIsNone(info["hub"]["peer_observation"])
            self.assertEqual(info["hub"]["directions"], [])
            with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                orca_relay._print_progress(info)
                text = output.getvalue()
            self.assertIn("unknown", text)
            self.assertIn("不等于 offline", text)
            self.assertIn("out-retained", text)
            self.assertNotIn("do not print body", text)
            self.assertEqual(info["pending_outbox"], 1)


if __name__ == "__main__":
    unittest.main()
