"""health.json 原子快照、三跳 status / check-ready 与 wait-outbound 回执测试。"""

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

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
for _p in (ROOT, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import orca_relay  # noqa: E402
from test_bridge_unit import CHAT_UUID, StubOrca  # noqa: E402
from test_e2e import CHANNEL, HubProcess, Peer, UUID_A, wait_until  # noqa: E402


RELAY_SCRIPT = os.path.join(ROOT, "orca_relay.py")
BINDING = orca_relay.validate_binding("chan", {"session": CHAT_UUID})
CFG = {"peer": "alice", "hub_url": "http://127.0.0.1:18765", "token_env": "MY_RELAY_TOKEN"}

OBS_BOB_ONLINE = {
    "peers": [
        {"peer": "alice", "state": "online", "reported_after_seq": 99,
         "reported_after_seq_at": "2026-12-26T13:00:00+00:00"},
        {"peer": "bob", "state": "online", "reported_after_seq": 82,
         "reported_after_seq_at": "2026-12-26T13:32:50+00:00",
         "unreported_by_author": {"alice": 4}},
    ]
}
OBS_BOB_OFFLINE = {
    "peers": [
        {"peer": "alice", "state": "online", "reported_after_seq": 99,
         "reported_after_seq_at": "2026-12-26T13:00:00+00:00"},
        {"peer": "bob", "state": "offline", "reported_after_seq": 82,
         "reported_after_seq_at": "2026-12-26T13:32:50+00:00",
         "unreported_by_author": {"alice": 1}},
    ]
}


def make_health(
    *,
    now: float | None = None,
    pid: int | None = None,
    phase: str = "running",
    heartbeat_at_ts: float | None = None,
    heartbeat_at: str | None = None,
    lth_status: str = "ok",
    hub_reachable: bool = True,
    last_error: str | None = None,
    failures: int = 0,
    pending: int = 0,
    confirmed_seq: int | None = 86,
    confirmed_at: str | None = "2026-12-26T14:00:00Z",
    peer_status: str = "online",
    cursor: int | None = 82,
    unacked: int | None = 4,
    peer_name: str = "bob",
    applied_seq: int = 86,
    channel: str = "chan",
) -> dict:
    now = time.time() if now is None else now
    hb = now if heartbeat_at_ts is None else heartbeat_at_ts
    return {
        "version": 1,
        "updated_at": orca_relay.iso_utc(now),
        "updated_at_ts": float(now),
        "peer": "alice",
        "hub_url": "http://127.0.0.1:18765",
        "bridge": {
            "pid": os.getpid() if pid is None else pid,
            "phase": phase,
            "heartbeat_at": heartbeat_at or orca_relay.iso_utc(hb),
            "heartbeat_at_ts": hb,
            "poll_interval": 2.0,
        },
        "tunnel": {"state": "running", "pid": 1234, "alive": True, "local_port": 18765},
        "channels": {
            channel: {
                "local_to_hub": {
                    "status": lth_status,
                    "hub_reachable": hub_reachable,
                    "last_ok_at": "2026-12-26T14:00:00Z",
                    "last_error": last_error,
                    "consecutive_failures": failures,
                    "pending_outbox_count": pending,
                    "last_confirmed_seq": confirmed_seq,
                    "last_confirmed_at": confirmed_at,
                },
                "hub_to_peer": {
                    "status": peer_status,
                    "peer_name": peer_name,
                    "peer_reported_cursor": cursor,
                    "peer_reported_at": "2026-12-26T13:32:50Z" if cursor is not None else None,
                    "unacked_count": unacked,
                },
                "local_session": {
                    "session": f"orca_session_id:{CHAT_UUID}",
                    "last_updated_at": 100,
                    "last_applied_seq": applied_seq,
                },
            }
        },
    }


def write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if isinstance(data, str):
            f.write(data)
        else:
            json.dump(data, f, ensure_ascii=False, indent=2)


def read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


class TestHealthHelpers(unittest.TestCase):
    def test_resolve_health_path(self):
        state = "/tmp/relay/state.json"
        self.assertEqual(orca_relay.resolve_health_path(state), "/tmp/relay/health.json")
        self.assertEqual(
            orca_relay.resolve_health_path(state, "/tmp/custom/h.json"), "/tmp/custom/h.json"
        )
        self.assertEqual(
            orca_relay.resolve_health_path(state, "~/x/health.json"),
            os.path.abspath(os.path.expanduser("~/x/health.json")),
        )

    def test_iso_utc_and_pid_alive(self):
        self.assertEqual(orca_relay.iso_utc(0), "1970-01-01T00:00:00Z")
        self.assertIsNone(orca_relay.iso_utc(None))
        self.assertIsNone(orca_relay.iso_utc(True))
        self.assertTrue(orca_relay.pid_alive(os.getpid()))
        self.assertFalse(orca_relay.pid_alive(0))
        self.assertFalse(orca_relay.pid_alive(-1))
        self.assertFalse(orca_relay.pid_alive(None))
        self.assertFalse(orca_relay.pid_alive(True))
        self.assertFalse(orca_relay.pid_alive(2**31 - 1))

    def test_summarize_peer_observation(self):
        summary = orca_relay.summarize_peer_observation(OBS_BOB_ONLINE, "alice")
        self.assertEqual(summary, {
            "status": "online",
            "peer_name": "bob",
            "peer_reported_cursor": 82,
            "peer_reported_at": "2026-12-26T13:32:50Z",
            "unacked_count": 4,
        })
        self.assertEqual(
            orca_relay.summarize_peer_observation(OBS_BOB_OFFLINE, "alice")["unacked_count"], 1
        )
        # 旧 hub / 无精确观测：unacked_count 必须为 None，不能用跨频道 seq 差值推算
        old_obs = {"peers": [
            {"peer": "alice", "state": "online"},
            {"peer": "bob", "state": "online", "reported_after_seq": 82},
        ]}
        self.assertIsNone(orca_relay.summarize_peer_observation(old_obs, "alice")["unacked_count"])
        # unreported_by_author 无本端条目表示本端 0 条未覆盖，而非 None
        zero_obs = {"peer_observation": {"peers": [
            {"peer": "bob", "state": "online", "reported_after_seq": 82,
             "unreported_by_author": {"carol": 3}},
        ]}}
        self.assertEqual(orca_relay.summarize_peer_observation(zero_obs, "alice")["unacked_count"], 0)
        self.assertEqual(
            orca_relay.summarize_peer_observation(OBS_BOB_OFFLINE, "alice")["status"], "stale"
        )
        self.assertIsNone(orca_relay.summarize_peer_observation(None, "alice"))
        self.assertIsNone(orca_relay.summarize_peer_observation(
            {"peers": [{"peer": "alice", "state": "online"}]}, "alice"
        ))
        self.assertIsNone(orca_relay.summarize_peer_observation(
            {"peers": [{"peer": "carol", "state": "weird"}]}, "alice"
        )["status"] == "unknown" and None)

    def test_evaluate_health_fresh_stale_dead_phase(self):
        now = 1_800_000_000.0
        fresh = make_health(now=now)
        ev = orca_relay.evaluate_health(fresh, now=now, pid_alive_fn=lambda pid: True)
        self.assertTrue(ev["live"]["healthy"])
        self.assertFalse(ev["live"]["heartbeat_stale"])
        self.assertEqual(ev["channels"]["chan"]["local_to_hub"]["status"], "ok")
        self.assertFalse(ev["channels"]["chan"]["local_to_hub"]["heartbeat_stale"])
        # 输入不被原地污染
        self.assertNotIn("live", fresh)
        self.assertNotIn("heartbeat_stale", fresh["channels"]["chan"]["local_to_hub"])

        stale = make_health(now=now, heartbeat_at_ts=now - 31)
        ev = orca_relay.evaluate_health(stale, now=now, pid_alive_fn=lambda pid: True)
        self.assertFalse(ev["live"]["healthy"])
        self.assertTrue(ev["live"]["heartbeat_stale"])
        self.assertIn("heartbeat_stale", ev["live"]["issues"])
        lth = ev["channels"]["chan"]["local_to_hub"]
        self.assertEqual(lth["status"], "down")
        self.assertFalse(lth["hub_reachable"])
        self.assertEqual(lth["down_reason"], "heartbeat_stale")

        dead = make_health(now=now)
        ev = orca_relay.evaluate_health(dead, now=now, pid_alive_fn=lambda pid: False)
        self.assertIn("bridge_pid_dead", ev["live"]["issues"])
        self.assertEqual(ev["channels"]["chan"]["local_to_hub"]["status"], "down")

        stopped = make_health(now=now, phase="stopped")
        ev = orca_relay.evaluate_health(stopped, now=now, pid_alive_fn=lambda pid: True)
        self.assertEqual(ev["live"]["issues"], ["bridge_phase=stopped"])
        self.assertIn("bridge_phase=stopped", ev["channels"]["chan"]["local_to_hub"]["down_reason"])

        # 30s 边界内仍健康
        edge = make_health(now=now, heartbeat_at_ts=now - 30)
        ev = orca_relay.evaluate_health(edge, now=now, pid_alive_fn=lambda pid: True)
        self.assertTrue(ev["live"]["healthy"])

    def test_format_three_hop_line(self):
        ok_line = orca_relay.format_three_hop_line(
            "chan", make_health(peer_status="online", cursor=86, unacked=0)["channels"]["chan"]
        )
        self.assertIn("✅ 本机→relay-host 正常 (hub_seq=86, pending=0)", ok_line)
        self.assertIn("✅ relay-host→bob 在线", ok_line)

        waiting = orca_relay.format_three_hop_line(
            "chan", make_health(peer_status="stale", lth_status="ok")["channels"]["chan"]
        )
        self.assertIn("⏳ relay-host→bob 待拉取", waiting)
        self.assertIn("peer_cursor=82", waiting)
        self.assertIn("unacked=4", waiting)
        self.assertIn("last_seen=2026-12-26T13:32:50Z", waiting)

        down = make_health(
            lth_status="down", hub_reachable=False, last_error="hub HTTP 401: unauthorized",
            pending=1, peer_status="unknown", cursor=None, unacked=None, peer_name=None,
        )["channels"]["chan"]
        down_line = orca_relay.format_three_hop_line("chan", down)
        self.assertIn("❌ 本机→relay-host 断链", down_line)
        self.assertIn("reason=hub HTTP 401: unauthorized", down_line)
        self.assertIn("pending=1", down_line)
        self.assertIn("❓ relay-host→对端 未知", down_line)

        self.assertIn("尚无健康快照", orca_relay.format_three_hop_line("chan", None))

    def test_tunnel_health_snapshot_uses_process_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = os.path.join(tmp, "tunnel.pid")
            snap = orca_relay.tunnel_health_snapshot(pid_file, "http://127.0.0.1:18765")
            self.assertEqual(snap, {"state": "stopped", "pid": None, "alive": False, "local_port": 18765})
            self.assertEqual(orca_relay.tunnel_health_snapshot(None, "http://127.0.0.1:18765")["state"], "unknown")

            import relay_runtime
            lease = relay_runtime.ProcessLease(pid_file, threading.Event(), kind="tunnel")
            with lease:
                lease.update(phase="running", child_pid=os.getpid())
                snap = orca_relay.tunnel_health_snapshot(pid_file, "https://relay.example/")
                self.assertEqual(snap["state"], "running")
                self.assertTrue(snap["alive"])
                self.assertEqual(snap["pid"], os.getpid())
                self.assertEqual(snap["local_port"], 443)
                lease.update(phase="backoff", child_pid=None)
                snap = orca_relay.tunnel_health_snapshot(pid_file, "http://127.0.0.1:18765")
                self.assertEqual(snap["state"], "backoff")
                self.assertFalse(snap["alive"])


class TestHealthStore(unittest.TestCase):
    def setUp(self):
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = self.tmp_ctx.name
        self.state_path = os.path.join(self.tmp, "state.json")
        self.health_path = os.path.join(self.tmp, "health.json")
        self.store = orca_relay.StateStore(self.state_path)
        ch = orca_relay.new_channel_state(BINDING, updated_at=100, applied_seq=7)
        ch["pending_outbox"] = [{"client_msg_id": "out-1", "body": "hello"}]
        ch["last_confirmed_outbound"] = {
            "client_msg_id": "out-0", "seq": 86, "confirmed_at": 1_800_000_000.0,
        }
        self.store.set_channel("chan", ch)
        self.now = [1_800_000_000.0]

    def make_store(self, poll_interval=2.0, token_env="MY_RELAY_TOKEN"):
        hs = orca_relay.HealthStore(
            self.health_path,
            CFG,
            self.store,
            poll_interval,
            wall_clock=lambda: self.now[0],
            token_env=token_env,
        )
        hs.set_channels({"chan": BINDING})
        return hs

    def test_schema_atomic_0600_and_no_secret(self):
        with unittest.mock.patch.dict(os.environ, {"MY_RELAY_TOKEN": "dummy-relay-token-value"}):
            hs = self.make_store()
            hs.start()
            raw = read_text(self.health_path)
            self.assertNotIn("dummy-relay-token-value", raw)
            self.assertEqual(stat.S_IMODE(os.stat(self.health_path).st_mode), 0o600)
            self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith(".tmp-")], [])
            data = json.loads(raw)
            self.assertEqual(data["version"], 1)
            self.assertEqual(data["updated_at"], "2027-01-15T08:00:00Z")
            self.assertEqual(data["updated_at_ts"], 1_800_000_000.0)
            self.assertEqual(data["peer"], "alice")
            self.assertEqual(data["hub_url"], "http://127.0.0.1:18765")
            self.assertEqual(data["bridge"], {
                "pid": os.getpid(),
                "phase": "running",
                "heartbeat_at": "2027-01-15T08:00:00Z",
                "heartbeat_at_ts": 1_800_000_000.0,
                "poll_interval": 2.0,
            })
            self.assertEqual(set(data["tunnel"]), {"state", "pid", "alive", "local_port"})
            ch = data["channels"]["chan"]
            self.assertEqual(set(ch), {"local_to_hub", "hub_to_peer", "local_session"})
            lth = ch["local_to_hub"]
            self.assertEqual(lth["status"], "degraded")
            self.assertFalse(lth["hub_reachable"])
            self.assertIsNone(lth["last_ok_at"])
            self.assertIsNone(lth["last_error"])
            self.assertEqual(lth["consecutive_failures"], 0)
            self.assertEqual(lth["pending_outbox_count"], 1)
            self.assertEqual(lth["last_confirmed_seq"], 86)
            self.assertEqual(lth["last_confirmed_at"], "2027-01-15T08:00:00Z")
            self.assertEqual(ch["hub_to_peer"], {
                "status": "unknown", "peer_name": None,
                "peer_reported_cursor": None, "peer_reported_at": None, "unacked_count": None,
            })
            self.assertEqual(ch["local_session"], {
                "session": f"orca_session_id:{CHAT_UUID}",
                "last_updated_at": 100,
                "last_applied_seq": 7,
            })

    def test_channel_ok_observation_unacked_and_stale(self):
        hs = self.make_store()
        hs.start()
        self.now[0] += 5
        hs.channel_ok("chan", observation=OBS_BOB_ONLINE)
        data = read_json(self.health_path)
        ch = data["channels"]["chan"]
        lth = ch["local_to_hub"]
        self.assertEqual(lth["status"], "ok")
        self.assertTrue(lth["hub_reachable"])
        self.assertEqual(lth["last_ok_at"], "2027-01-15T08:00:05Z")
        self.assertIsNone(lth["last_error"])
        self.assertEqual(lth["consecutive_failures"], 0)
        self.assertEqual(ch["hub_to_peer"], {
            "status": "online",
            "peer_name": "bob",
            "peer_reported_cursor": 82,
            "peer_reported_at": "2026-12-26T13:32:50Z",
            "unacked_count": 4,
        })
        self.assertEqual(data["bridge"]["heartbeat_at_ts"], self.now[0])

        # 对端 offline -> stale；unacked_count 跟随观测的 unreported_by_author 精确值
        hs.channel_ok("chan", observation=OBS_BOB_OFFLINE)
        ch = read_json(self.health_path)["channels"]["chan"]
        self.assertEqual(ch["hub_to_peer"]["status"], "stale")
        self.assertEqual(ch["hub_to_peer"]["unacked_count"], 1)

        # 清理 last_confirmed_outbound 不影响观测侧 unacked_count
        self.store.mutate_channel("chan", lambda c: c.pop("last_confirmed_outbound", None))
        hs.channel_ok("chan", observation=OBS_BOB_ONLINE)
        ch = read_json(self.health_path)["channels"]["chan"]
        self.assertIsNone(ch["local_to_hub"]["last_confirmed_seq"])
        self.assertIsNone(ch["local_to_hub"]["last_confirmed_at"])
        self.assertEqual(ch["hub_to_peer"]["unacked_count"], 4)

        # 仅本端观测时不覆盖已有 hub_to_peer
        self.store.mutate_channel("chan", lambda c: c.update(
            last_confirmed_outbound={"client_msg_id": "x", "seq": 80, "confirmed_at": 1}
        ))
        hs.channel_ok("chan", observation=OBS_BOB_OFFLINE)
        hs.channel_ok("chan", observation={"peers": [{"peer": "alice", "state": "online"}]})
        ch = read_json(self.health_path)["channels"]["chan"]
        self.assertEqual(ch["hub_to_peer"]["status"], "stale")
        self.assertEqual(ch["hub_to_peer"]["unacked_count"], 1)

        # 跨频道全局 seq 差值很大也不得混入 unacked_count；无精确观测为 null
        self.store.mutate_channel("chan", lambda c: c.update(
            last_confirmed_outbound={"client_msg_id": "x", "seq": 500, "confirmed_at": 1}
        ))
        hs.channel_ok("chan", observation=OBS_BOB_ONLINE)
        ch = read_json(self.health_path)["channels"]["chan"]
        self.assertEqual(ch["local_to_hub"]["last_confirmed_seq"], 500)
        self.assertEqual(ch["hub_to_peer"]["unacked_count"], 4)
        hs.channel_ok("chan", observation={"peers": [
            {"peer": "bob", "state": "online", "reported_after_seq": 82},
        ]})
        ch = read_json(self.health_path)["channels"]["chan"]
        self.assertIsNone(ch["hub_to_peer"]["unacked_count"])

    def test_error_transitions_redaction_and_recovery(self):
        with unittest.mock.patch.dict(os.environ, {"MY_RELAY_TOKEN": "dummy-relay-token-value"}):
            hs = self.make_store()
            hs.start()
            hs.channel_error(
                "chan",
                "HubHttpError: auth dummy-relay-token-value failed Authorization: Bearer abc.def",
                failures=1,
            )
            lth = read_json(self.health_path)["channels"]["chan"]["local_to_hub"]
            self.assertEqual(lth["status"], "degraded")
            self.assertFalse(lth["hub_reachable"])
            self.assertEqual(lth["consecutive_failures"], 1)
            self.assertNotIn("dummy-relay-token-value", lth["last_error"])
            self.assertNotIn("abc.def", lth["last_error"])
            self.assertIn("***", lth["last_error"])

            hs.channel_error("chan", "timeout", failures=3)
            lth = read_json(self.health_path)["channels"]["chan"]["local_to_hub"]
            self.assertEqual(lth["status"], "down")
            self.assertEqual(lth["consecutive_failures"], 3)

            hs.channel_error("chan", "hub HTTP 403: forbidden", permanent=True, failures=1)
            lth = read_json(self.health_path)["channels"]["chan"]["local_to_hub"]
            self.assertEqual(lth["status"], "down")
            self.assertEqual(lth["last_error"], "hub HTTP 403: forbidden")
            self.assertEqual(lth["consecutive_failures"], 1)

            hs.channel_ok("chan", observation=OBS_BOB_ONLINE)
            lth = read_json(self.health_path)["channels"]["chan"]["local_to_hub"]
            self.assertEqual(lth["status"], "ok")
            self.assertTrue(lth["hub_reachable"])
            self.assertIsNone(lth["last_error"])
            self.assertEqual(lth["consecutive_failures"], 0)

    def test_heartbeat_throttle_stop_and_write_failure(self):
        hs = self.make_store(poll_interval=2.0)
        hs.start()
        started = read_json(self.health_path)["updated_at_ts"]
        self.now[0] += 1.0
        self.assertFalse(hs.heartbeat_if_due())
        self.assertEqual(read_json(self.health_path)["updated_at_ts"], started)
        self.now[0] += 1.0
        self.assertTrue(hs.heartbeat_if_due())
        self.assertEqual(read_json(self.health_path)["updated_at_ts"], self.now[0])
        self.assertEqual(
            read_json(self.health_path)["bridge"]["heartbeat_at_ts"], self.now[0]
        )

        self.now[0] += 5
        hs.touch()
        self.assertEqual(read_json(self.health_path)["bridge"]["heartbeat_at_ts"], self.now[0])

        hs.stop()
        data = read_json(self.health_path)
        self.assertEqual(data["bridge"]["phase"], "stopped")
        lth = data["channels"]["chan"]["local_to_hub"]
        self.assertEqual(lth["status"], "down")
        self.assertFalse(lth["hub_reachable"])
        self.assertEqual(lth["last_error"], "bridge stopped")
        self.assertFalse(hs.heartbeat_if_due())

        # 已有 last_error 时 stop 不覆盖
        hs2 = self.make_store()
        hs2.start()
        hs2.channel_error("chan", "hub HTTP 502: bad gateway", failures=1)
        hs2.stop()
        self.assertEqual(
            read_json(self.health_path)["channels"]["chan"]["local_to_hub"]["last_error"],
            "hub HTTP 502: bad gateway",
        )

        # 写入失败不得抛出打断中继
        bad = orca_relay.HealthStore(
            os.path.join(self.tmp, "as-dir"), CFG, self.store, 1.0,
            wall_clock=lambda: self.now[0],
        )
        os.makedirs(os.path.join(self.tmp, "as-dir"), exist_ok=True)
        bad.set_channels({"chan": BINDING})
        bad.start()
        bad.channel_ok("chan")
        bad.stop()

    def test_config_reload_adds_and_removes_channels(self):
        hs = self.make_store()
        hs.start()
        other = orca_relay.validate_binding("two", {"session": CHAT_UUID})
        hs.update_config({**CFG, "peer": "alice2"})
        hs.set_channels({"chan": BINDING, "two": other}, write=True)
        data = read_json(self.health_path)
        self.assertEqual(data["peer"], "alice2")
        self.assertEqual(set(data["channels"]), {"chan", "two"})
        hs.set_channels({"two": other}, write=True)
        self.assertEqual(set(read_json(self.health_path)["channels"]), {"two"})


class _ScriptedHub:
    def __init__(self, observation=None, failures=()):
        self.failures = list(failures)
        self.observation = observation
        self.messages = []
        self.latest = 5
        self.polls = []
        self.posts = []

    def get_messages(self, channel, after_seq, wait, limit):
        self.polls.append((channel, after_seq))
        if self.failures:
            raise self.failures.pop(0)
        return {"ok": True, "channel": channel, "messages": self.messages,
                "latest_seq": self.latest, "paused": False}

    def post_message(self, channel, client_msg_id, body, source_session=None, hop=0):
        self.posts.append((channel, client_msg_id, body))
        self.latest += 1
        return {"ok": True, "message": {
            "channel": channel, "client_msg_id": client_msg_id, "body": body,
            "author_peer": "alice", "seq": self.latest, "hop": hop,
        }, "duplicated": False}

    def status(self, channel):
        return {"ok": True, "channel": channel, "paused": False, "last_seq": self.latest,
                "message_count": self.latest, "peer_observation": self.observation}


class TestWorkerHealthHooks(unittest.TestCase):
    def setUp(self):
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = self.tmp_ctx.name
        self.health_path = os.path.join(self.tmp, "health.json")
        self.store = orca_relay.StateStore(os.path.join(self.tmp, "state.json"))
        self.store.set_channel(
            "chan", orca_relay.new_channel_state(BINDING, updated_at=100, applied_seq=5)
        )
        self.wall = [1_800_000_000.0]
        self.health = orca_relay.HealthStore(
            self.health_path, CFG, self.store, 0.05,
            wall_clock=lambda: self.wall[0], token_env="ISOLATED_TOKEN",
        )
        self.health.set_channels({"chan": BINDING})
        self.health.start()
        self.orca = StubOrca()
        self.orca.agents = [{
            "orcaSessionId": CHAT_UUID, "kind": "chat", "state": "done",
            "updatedAt": 100, "lastAssistantMessage": "NO_REPLY",
        }]
        self.hub = _ScriptedHub(observation=OBS_BOB_ONLINE)
        self.clock_now = [0.0]

        def clock():
            return self.clock_now[0]

        self.clock = clock
        self.ctx = orca_relay.BridgeContext(
            {**CFG, "peer": "alice"},
            self.store, self.orca, 0.05, 1.0, 2.0,
            clock=clock, wait=lambda e, s: None,
            health_store=self.health, wall_clock=lambda: self.wall[0],
        )
        self.ctx.make_hub = lambda: self.hub
        self.worker = orca_relay.ChannelWorker("chan", BINDING, self.ctx)

    def health_channel(self):
        return read_json(self.health_path)["channels"]["chan"]

    def test_success_records_ok_and_peer_observation(self):
        self.worker.sync_once(0)
        ch = self.health_channel()
        self.assertEqual(ch["local_to_hub"]["status"], "ok")
        self.assertTrue(ch["local_to_hub"]["hub_reachable"])
        self.assertEqual(ch["local_to_hub"]["consecutive_failures"], 0)
        self.assertEqual(ch["hub_to_peer"]["status"], "online")
        self.assertEqual(ch["hub_to_peer"]["peer_reported_cursor"], 82)
        self.assertEqual(ch["local_session"]["last_applied_seq"], 5)

    def test_transient_failures_escalate_then_recover(self):
        for attempt in range(3):
            self.hub.failures = [orca_relay.HubConnectionError("hub offline")]
            self.worker.sync_once(0)
            ch = self.health_channel()
            self.assertEqual(ch["local_to_hub"]["consecutive_failures"], attempt + 1)
            self.assertFalse(ch["local_to_hub"]["hub_reachable"])
            self.assertIn("offline", ch["local_to_hub"]["last_error"])
            self.assertEqual(
                ch["local_to_hub"]["status"], "degraded" if attempt < 2 else "down"
            )
            self.clock_now[0] += 30.0
        self.worker.sync_once(0)
        ch = self.health_channel()
        self.assertEqual(ch["local_to_hub"]["status"], "ok")
        self.assertEqual(ch["local_to_hub"]["consecutive_failures"], 0)
        self.assertIsNone(ch["local_to_hub"]["last_error"])

    def test_permanent_auth_failure_marks_down(self):
        import relay_runtime  # noqa: F401  (keep module import local style)
        self.hub.failures = [orca_relay.HubHttpError(403, {"message": "forbidden"})]
        with self.assertLogs("orca-relay.channel.chan", level="ERROR"):
            self.worker.start()
            self.worker.join(timeout=2)
        self.assertFalse(self.worker.is_alive())
        ch = self.health_channel()
        self.assertEqual(ch["local_to_hub"]["status"], "down")
        self.assertFalse(ch["local_to_hub"]["hub_reachable"])
        self.assertIn("403", ch["local_to_hub"]["last_error"])
        self.assertGreaterEqual(ch["local_to_hub"]["consecutive_failures"], 1)

    def test_successful_push_immediately_confirms_seq_and_clears_pending(self):
        self.orca.agents[0].update(updatedAt=200, lastAssistantMessage="answer for hub")
        self.orca.read_queue = [{"state": "done", "entries": [
            {"kind": "message", "role": "user", "text": "human"},
            {"kind": "message", "role": "assistant", "text": "answer for hub"},
        ]}]
        self.hub.observation = {
            "peers": [
                {"peer": "alice", "state": "online", "reported_after_seq": 6},
                {"peer": "bob", "state": "online", "reported_after_seq": 6,
                 "reported_after_seq_at": "2026-12-26T13:40:00+00:00",
                 "unreported_by_author": {"alice": 0}},
            ]
        }
        self.worker.sync_once(0)
        self.assertEqual(len(self.hub.posts), 1)
        ch = self.health_channel()
        self.assertEqual(ch["local_to_hub"]["status"], "ok")
        self.assertEqual(ch["local_to_hub"]["last_confirmed_seq"], 6)
        self.assertEqual(ch["local_to_hub"]["pending_outbox_count"], 0)
        self.assertIsNotNone(ch["local_to_hub"]["last_confirmed_at"])
        self.assertEqual(ch["hub_to_peer"]["peer_reported_cursor"], 6)
        self.assertEqual(ch["hub_to_peer"]["unacked_count"], 0)

    def test_paused_touches_heartbeat(self):
        self.store.mutate_channel("chan", lambda c: c.update(paused=True))
        before = read_json(self.health_path)["bridge"]["heartbeat_at_ts"]
        self.wall[0] += 10
        self.worker.sync_once(0)
        after = read_json(self.health_path)["bridge"]["heartbeat_at_ts"]
        self.assertEqual(after, before + 10)


class TestStatusAndWaitOutboundCli(unittest.TestCase):
    def setUp(self):
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = self.tmp_ctx.name
        self.relay_dir = os.path.join(self.tmp, "relay")
        self.config_path = os.path.join(self.relay_dir, "config.json")
        self.state_path = os.path.join(self.relay_dir, "state.json")
        self.health_path = os.path.join(self.relay_dir, "health.json")
        orca_relay.save_config(self.config_path, {
            "hub_url": "http://127.0.0.1:18765",
            "peer": "alice",
            "token_env": "MY_RELAY_TOKEN",
            "channels": {"chan": BINDING},
        })
        self.store = orca_relay.StateStore(self.state_path)
        self.store.set_channel(
            "chan", orca_relay.new_channel_state(BINDING, updated_at=100, applied_seq=86)
        )
        self.env = os.environ.copy()
        for key in ("ORCA_RELAY_TOKEN", "MY_RELAY_TOKEN", "ORCA_RELAY_CONFIG"):
            self.env.pop(key, None)
        self.env["HOME"] = self.tmp

    def cli(self, *args, env=None, timeout=20.0):
        return subprocess.run(
            [sys.executable, RELAY_SCRIPT, "--config", self.config_path, *args],
            env=self.env if env is None else env,
            capture_output=True, text=True, timeout=timeout,
        )

    def test_status_without_token_reads_health_readonly(self):
        write_json(self.health_path, make_health())
        proc = self.cli("status", "chan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("✅ 本机→relay-host 正常 (hub_seq=86, pending=0)", proc.stdout)
        self.assertIn("⏳ relay-host→bob 待拉取", proc.stdout)
        self.assertIn("unacked=4", proc.stdout)
        self.assertIn("hub: 不可用", proc.stdout)  # 无 token 时只读，不报错退出

        proc = self.cli("status", "chan", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["channel"], "chan")
        self.assertIsNone(payload["hub"])
        self.assertIn("MY_RELAY_TOKEN", payload["hub_error"])
        self.assertEqual(payload["health"]["local_to_hub"]["status"], "ok")
        self.assertTrue(payload["health_live"]["healthy"])
        self.assertEqual(payload["health_path"], self.health_path)
        self.assertNotIn("Bearer", proc.stdout)

    def test_status_all_channels_json_and_custom_health_path(self):
        other_health = os.path.join(self.tmp, "custom-health.json")
        wrote = make_health()
        wrote["channels"]["chan"]["local_to_hub"]["last_confirmed_seq"] = 99
        write_json(other_health, wrote)
        proc = self.cli("status", "--json", "--health", other_health)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["health_path"], other_health)
        self.assertEqual(payload["health"]["channels"]["chan"]["local_to_hub"]["last_confirmed_seq"], 99)
        self.assertEqual(len(payload["channels"]), 1)
        self.assertEqual(payload["channels"][0]["health"]["local_to_hub"]["status"], "ok")

        proc = self.cli("status", "--check-ready", "--health", other_health, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ready"])
        self.assertTrue(payload["channels"][0]["ready"])

    def test_status_stale_heartbeat_dead_pid_stopped_and_check_ready(self):
        now = time.time()
        write_json(self.health_path, make_health(now=now, heartbeat_at_ts=now - 120))
        proc = self.cli("status", "chan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("本机→relay-host 断链", proc.stdout)
        self.assertIn("heartbeat_stale", proc.stdout)
        payload = json.loads(self.cli("status", "chan", "--json").stdout)
        lth = payload["health"]["local_to_hub"]
        self.assertEqual(lth["status"], "down")
        self.assertFalse(lth["hub_reachable"])
        self.assertTrue(lth["heartbeat_stale"])
        self.assertIn("heartbeat_stale", lth["down_reason"])
        self.assertTrue(payload["health_live"]["heartbeat_stale"])

        check = self.cli("status", "--check-ready")
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("NOT_READY", check.stdout)
        self.assertIn("heartbeat_stale", check.stdout)
        check_json = json.loads(self.cli("status", "--check-ready", "--json").stdout)
        self.assertFalse(check_json["ready"])
        self.assertIn("heartbeat_stale", check_json["channels"][0]["reason"])

        write_json(self.health_path, make_health(now=now, pid=2**31 - 1))
        check = self.cli("status", "--check-ready")
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("bridge_pid_dead", check.stdout)

        write_json(self.health_path, make_health(now=now, phase="stopped"))
        check = self.cli("status", "--check-ready")
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("bridge_phase=stopped", check.stdout)

        write_json(self.health_path, make_health(
            now=now, lth_status="degraded", hub_reachable=False,
            last_error="hub HTTP 502: bad gateway", failures=2,
        ))
        check = self.cli("status", "--check-ready")
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("hub HTTP 502: bad gateway", check.stdout)

    def test_status_missing_corrupt_and_unbound(self):
        proc = self.cli("status", "chan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("尚未生成", proc.stdout)
        payload = json.loads(self.cli("status", "chan", "--json").stdout)
        self.assertEqual(payload["health_error"], "missing")
        self.assertIsNone(payload["health"])
        check = self.cli("status", "--check-ready")
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("missing", check.stdout)

        write_json(self.health_path, "{not-json")
        proc = self.cli("status", "chan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("不可用", proc.stdout)
        payload = json.loads(self.cli("status", "chan", "--json").stdout)
        self.assertTrue(payload["health_error"].startswith("corrupt:"))
        self.assertNotEqual(self.cli("status", "--check-ready").returncode, 0)

        unbound = self.cli("status", "nope")
        self.assertNotEqual(unbound.returncode, 0)
        self.assertIn("未绑定", unbound.stderr)

    def test_status_readonly_does_not_create_or_modify_health(self):
        write_json(self.health_path, make_health())
        before = read_text(self.health_path)
        before_stat = os.stat(self.health_path)
        self.cli("status", "chan")
        self.cli("status", "--json")
        self.cli("status", "--check-ready")
        self.assertEqual(read_text(self.health_path), before)
        self.assertEqual(os.stat(self.health_path).st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(os.listdir(self.relay_dir).count("health.json"), 1)

    def test_wait_outbound_success_json_and_human(self):
        write_json(self.health_path, make_health())
        proc = self.cli("wait-outbound", "chan", "--after-seq", "85", "--timeout", "2")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("出站已确认落 Hub", proc.stdout)
        self.assertIn("seq=86", proc.stdout)
        self.assertIn("三跳回执", proc.stdout)
        self.assertIn("relay-host→bob 待拉取", proc.stdout)
        self.assertIn("peer_cursor=82", proc.stdout)

        proc = self.cli("wait-outbound", "chan", "--after-seq", "85", "--timeout", "2", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["seq"], 86)
        self.assertEqual(payload["after_seq"], 85)
        self.assertEqual(payload["pending_outbox_count"], 0)
        self.assertEqual(payload["hub_to_peer"]["peer_reported_cursor"], 82)
        self.assertEqual(payload["hub_to_peer"]["unacked_count"], 4)
        self.assertEqual(payload["hub_to_peer"]["status"], "online")
        self.assertIn("本机→relay-host 正常", payload["three_hop"])

    def test_wait_outbound_polls_until_confirmed_and_pending_zero(self):
        write_json(self.health_path, make_health(
            confirmed_seq=5, pending=1, confirmed_at="2026-12-26T13:00:00Z"
        ))
        proc = subprocess.Popen(
            [sys.executable, RELAY_SCRIPT, "--config", self.config_path,
             "wait-outbound", "chan", "--after-seq", "5", "--timeout", "5", "--json"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.35)
        self.assertIsNone(proc.poll())  # pending=1 时不得提前成功
        write_json(self.health_path, make_health(
            confirmed_seq=6, pending=0, confirmed_at="2026-12-26T13:00:05Z"
        ))
        out, err = proc.communicate(timeout=6)
        self.assertEqual(proc.returncode, 0, out + err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["seq"], 6)

    def test_wait_outbound_timeout_reports_stuck_hop_and_last_error(self):
        write_json(self.health_path, make_health(
            lth_status="degraded", hub_reachable=True, failures=2, pending=2,
            last_error="hub HTTP 502: bad gateway", confirmed_seq=86,
        ))
        proc = self.cli("wait-outbound", "chan", "--after-seq", "86", "--timeout", "0.4")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("stuck_at=local_to_hub(hub_push_pending)", proc.stdout)
        self.assertIn("last_error=hub HTTP 502: bad gateway", proc.stdout)

        proc = self.cli("wait-outbound", "chan", "--after-seq", "86", "--timeout", "0.4", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["timed_out"])
        self.assertEqual(payload["stuck_hop"], "local_to_hub(hub_push_pending)")
        self.assertEqual(payload["last_error"], "hub HTTP 502: bad gateway")

        # ok 但序号未推进：停在 local_to_hub/local_session
        write_json(self.health_path, make_health(confirmed_seq=86, pending=0))
        proc = self.cli("wait-outbound", "chan", "--after-seq", "86", "--timeout", "0.3", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["timed_out"])
        self.assertEqual(payload["stuck_hop"], "local_to_hub/local_session(not_confirmed)")

        # degraded 但 hub_reachable=True 且历史 seq/pending 已满足：不得成功，超时非零
        write_json(self.health_path, make_health(
            lth_status="degraded", hub_reachable=True, confirmed_seq=86, pending=0,
        ))
        proc = self.cli("wait-outbound", "chan", "--after-seq", "85", "--timeout", "0.3", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["timed_out"])
        self.assertFalse(payload["ok"])

        # 健康文件中没有该通道
        write_json(self.health_path, {"version": 1, "channels": {}})
        proc = self.cli("wait-outbound", "chan", "--after-seq", "1", "--timeout", "0.2", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["stuck_hop"], "health_missing")

    def test_wait_outbound_broken_link_fails_fast(self):
        now = time.time()
        write_json(self.health_path, make_health(
            now=now, lth_status="down", hub_reachable=False, failures=3, pending=1,
            last_error="hub HTTP 401: unauthorized", confirmed_seq=5,
        ))
        started = time.monotonic()
        proc = self.cli(
            "wait-outbound", "chan", "--after-seq", "5", "--timeout", "10", "--json"
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 1)
        self.assertLess(elapsed, 5.0)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["timed_out"])
        self.assertIn("local_to_hub", payload["stuck_hop"])
        self.assertIn("401", payload["last_error"])
        self.assertIn("本机→relay-host 断链", payload["three_hop"])

        # 心跳超时同样快速失败，不空等到 timeout
        write_json(self.health_path, make_health(now=now, heartbeat_at_ts=now - 120))
        started = time.monotonic()
        proc = self.cli(
            "wait-outbound", "chan", "--after-seq", "86", "--timeout", "10", "--json"
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0)
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["timed_out"])
        self.assertIn("heartbeat_stale", payload["last_error"])

    def test_wait_outbound_historical_seq_but_broken_link_fails_fast(self):
        now = time.time()
        cases = [
            ("dead_pid", make_health(now=now, pid=2**31 - 1, confirmed_seq=86, pending=0),
             "bridge_pid_dead"),
            ("stale_heartbeat",
             make_health(now=now, heartbeat_at_ts=now - 120, confirmed_seq=86, pending=0),
             "heartbeat_stale"),
            ("phase_stopped", make_health(now=now, phase="stopped", confirmed_seq=86, pending=0),
             "bridge_phase=stopped"),
            ("status_down", make_health(
                now=now, lth_status="down", hub_reachable=False, confirmed_seq=86,
                pending=0, last_error="hub HTTP 401: unauthorized",
            ), "401"),
            ("hub_unreachable_degraded", make_health(
                now=now, lth_status="degraded", hub_reachable=False, failures=1,
                confirmed_seq=86, pending=0, last_error="ConnectionRefusedError: refused",
            ), "ConnectionRefusedError"),
        ]
        for name, health, needle in cases:
            with self.subTest(case=name):
                write_json(self.health_path, health)
                started = time.monotonic()
                proc = self.cli(
                    "wait-outbound", "chan", "--after-seq", "85", "--timeout", "10", "--json"
                )
                elapsed = time.monotonic() - started
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertLess(elapsed, 5.0)
                payload = json.loads(proc.stdout)
                self.assertFalse(payload["ok"])
                self.assertFalse(payload["timed_out"])
                self.assertIn("local_to_hub", payload["stuck_hop"])
                self.assertIn(needle, payload["last_error"])

        # 人类输出同样非零并带 stuck hop/last_error
        write_json(self.health_path, make_health(
            now=now, pid=2**31 - 1, confirmed_seq=86, pending=0,
        ))
        proc = self.cli("wait-outbound", "chan", "--after-seq", "85", "--timeout", "10")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("stuck_at=local_to_hub(bridge_pid_dead)", proc.stdout)
        self.assertIn("last_error=bridge_pid_dead", proc.stdout)

    def test_wait_outbound_default_baseline_uses_current_confirmed_seq(self):
        write_json(self.health_path, make_health(confirmed_seq=86, pending=0))
        proc = self.cli("wait-outbound", "chan", "--timeout", "0.3", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["after_seq"], 86)
        self.assertTrue(payload["timed_out"])

        # 不传 --after-seq 时：以调用瞬间的 last_confirmed_seq 为基线，等待后续新确认
        proc = subprocess.Popen(
            [sys.executable, RELAY_SCRIPT, "--config", self.config_path,
             "wait-outbound", "chan", "--timeout", "5", "--json"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.35)
        self.assertIsNone(proc.poll())
        write_json(self.health_path, make_health(confirmed_seq=87, pending=0))
        out, err = proc.communicate(timeout=6)
        self.assertEqual(proc.returncode, 0, out + err)
        payload = json.loads(out)
        self.assertEqual(payload["after_seq"], 86)
        self.assertEqual(payload["seq"], 87)


class TestUpHealthE2E(unittest.TestCase):
    def test_up_maintains_health_status_readonly_and_wait_outbound(self):
        tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_ctx.cleanup)
        root = tmp_ctx.name
        token_a = "hub-token-alice-health-0123456789"
        token_b = "hub-token-bob-health-fedcba9876"
        hub = HubProcess(root, {"alice": token_a, "bob": token_b})
        self.addCleanup(hub.stop)
        peer = Peer(root, "alice", "alice", UUID_A, token_a, hub.url)
        self.addCleanup(peer.stop)
        peer.init()
        peer.bind(CHANNEL)
        peer.start_up(poll_interval=0.2, wait_timeout=2.0, total_wait=5.0)
        health_path = os.path.join(peer.dir, "health.json")
        wait_until(lambda: os.path.exists(health_path), timeout=8.0, msg="health.json exists")

        def current():
            return read_json(health_path)

        wait_until(
            lambda: current().get("channels", {}).get(CHANNEL, {})
            .get("local_to_hub", {}).get("status") == "ok",
            timeout=10.0,
            msg="health local_to_hub ok",
            debug=lambda: json.dumps(current(), ensure_ascii=False, indent=2),
        )
        data = current()
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["peer"], "alice")
        self.assertEqual(data["hub_url"], hub.url)
        self.assertEqual(data["bridge"]["phase"], "running")
        self.assertEqual(data["bridge"]["pid"], peer.proc.pid)
        self.assertEqual(data["bridge"]["poll_interval"], 0.2)
        self.assertEqual(set(data["tunnel"]), {"state", "pid", "alive", "local_port"})
        ch = data["channels"][CHANNEL]
        self.assertEqual(set(ch), {"local_to_hub", "hub_to_peer", "local_session"})
        self.assertEqual(ch["local_session"]["session"], peer.session)
        self.assertTrue(ch["local_to_hub"]["hub_reachable"])
        self.assertEqual(ch["local_to_hub"]["pending_outbox_count"], 0)
        self.assertEqual(stat.S_IMODE(os.stat(health_path).st_mode), 0o600)
        raw = read_text(health_path)
        self.assertNotIn(token_a, raw)
        self.assertNotIn(token_b, raw)
        self.assertEqual([n for n in os.listdir(peer.dir) if n.startswith(".tmp-")], [])

        # 无 token 只读 status / check-ready
        env = peer.env()
        env.pop(peer.token_env)
        status_json = subprocess.run(
            [sys.executable, RELAY_SCRIPT, "--config", peer.config_path,
             "status", CHANNEL, "--json"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(status_json.returncode, 0, status_json.stderr)
        payload = json.loads(status_json.stdout)
        self.assertEqual(payload["health"]["local_to_hub"]["status"], "ok")
        self.assertTrue(payload["health_live"]["healthy"])
        self.assertIn(peer.token_env, payload["hub_error"])
        self.assertNotIn(token_a, status_json.stdout + status_json.stderr)

        status_human = subprocess.run(
            [sys.executable, RELAY_SCRIPT, "--config", peer.config_path, "status", CHANNEL],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(status_human.returncode, 0, status_human.stderr)
        self.assertIn("本机→relay-host 正常", status_human.stdout)
        self.assertNotIn(token_a, status_human.stdout + status_human.stderr)

        ready = subprocess.run(
            [sys.executable, RELAY_SCRIPT, "--config", peer.config_path, "status", "--check-ready"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ready.returncode, 0, ready.stdout + ready.stderr)
        self.assertIn("READY", ready.stdout)

        # 触发一条本机出站，wait-outbound 返回三跳回执（无需 token）
        peer.human_turn("health e2e question", "health e2e answer")
        wait_proc = subprocess.run(
            [sys.executable, RELAY_SCRIPT, "--config", peer.config_path,
             "wait-outbound", CHANNEL, "--after-seq", "0", "--timeout", "10", "--json"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(wait_proc.returncode, 0, wait_proc.stdout + wait_proc.stderr)
        receipt = json.loads(wait_proc.stdout)
        self.assertTrue(receipt["ok"])
        self.assertGreaterEqual(receipt["seq"], 1)
        self.assertEqual(receipt["pending_outbox_count"], 0)
        self.assertIn("本机→relay-host 正常", receipt["three_hop"])
        self.assertNotIn(token_a, wait_proc.stdout + wait_proc.stderr)

        # 优雅退出落 stopped
        peer.proc.terminate()
        peer.proc.wait(timeout=8)
        wait_until(
            lambda: current().get("bridge", {}).get("phase") == "stopped",
            timeout=8.0,
            msg="health stopped",
            debug=lambda: json.dumps(current(), ensure_ascii=False, indent=2),
        )
        data = current()
        self.assertEqual(data["bridge"]["phase"], "stopped")
        lth = data["channels"][CHANNEL]["local_to_hub"]
        self.assertEqual(lth["status"], "down")
        self.assertFalse(lth["hub_reachable"])
        self.assertTrue(lth["last_error"])


if __name__ == "__main__":
    unittest.main()
