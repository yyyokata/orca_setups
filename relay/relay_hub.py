#!/usr/bin/env python3
"""orca-session-relay 中继端（部署在 relay-host）。

职责边界：
- 只做极轻量的纯消息中继与 SQLite 持久化；
- 不跑 Bot、不调模型、不配 Magpie、不碰各自宿主机终端；
- 默认只绑定 127.0.0.1，跨机访问通过各端本机 SSH -L 端口转发；
- 每个 Peer 使用独立 Bearer Token，服务端强制以 Token 对应的 peer 作为 author_peer。

纯 Python 3 标准库实现，无第三方依赖。
"""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import hmac
import json
import logging
import math
import os
import re
import secrets
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
DEFAULT_DB = "~/.orca-relay/relay.db"
DEFAULT_TOKENS_FILE = "~/.orca-relay/tokens.json"

MAX_WAIT_SECONDS = 25.0
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_BODY_CHARS = 1_000_000
MAX_CLIENT_MSG_ID_CHARS = 200
MAX_SOURCE_SESSION_CHARS = 512
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
ONLINE_WINDOW_SECONDS = 60.0

CHANNEL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
PEER_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

logger = logging.getLogger("orca-relay-hub")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS channels (
    channel TEXT PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    client_msg_id TEXT NOT NULL UNIQUE,
    author_peer TEXT NOT NULL,
    source_session TEXT,
    hop INTEGER NOT NULL DEFAULT 0,
    body TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_channel_seq
    ON messages(channel, seq);
"""


class RelayHubError(Exception):
    """Hub 领域错误基类。"""


class ValidationError(RelayHubError):
    """请求参数校验失败（HTTP 400）。"""


class ChannelPaused(RelayHubError):
    """频道已暂停，拒绝写入（HTTP 409）。"""

    def __init__(self, channel: str):
        self.channel = channel
        super().__init__(f"channel {channel!r} is paused")


class ApiError(Exception):
    """HTTP 层错误，直接映射为 JSON 错误响应。"""

    def __init__(self, status: int, error: str, message: str):
        self.status = status
        self.error = error
        self.message = message
        super().__init__(message)


# ---------------------------------------------------------------------------
# Token 文件
# ---------------------------------------------------------------------------


def validate_peer_name(peer: str) -> str:
    if not isinstance(peer, str) or not PEER_NAME_RE.match(peer):
        raise ValueError(
            f"非法 peer 名称 {peer!r}：只允许字母、数字、下划线、点和连字符，长度 1~64"
        )
    return peer


def load_tokens_file(path: str) -> dict[str, str]:
    """读取 token -> peer 映射。

    支持三种格式：
    - {"tokens": {"<token>": "<peer>", ...}}（init-tokens 生成的标准格式）
    - {"peers": {"<peer>": "<token>", ...}}
    - {"<token>": "<peer>", ...}
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except OSError as e:
        raise RelayHubError(f"无法读取 tokens 文件 {path}: {e}") from e
    except json.JSONDecodeError as e:
        raise RelayHubError(f"tokens 文件不是合法 JSON {path}: {e}") from e

    if not isinstance(data, dict):
        raise RelayHubError(f"tokens 文件必须是 JSON 对象: {path}")

    raw: dict = {}
    if isinstance(data.get("tokens"), dict):
        raw = data["tokens"]
    elif isinstance(data.get("peers"), dict):
        for peer, token in data["peers"].items():
            if isinstance(token, str):
                raw[token] = peer
    else:
        raw = data

    mapping: dict[str, str] = {}
    for token, peer in raw.items():
        if not isinstance(token, str) or not isinstance(peer, str):
            raise RelayHubError(f"tokens 文件条目必须是 token -> peer 字符串映射: {path}")
        token = token.strip()
        peer = peer.strip()
        if not token or not peer:
            raise RelayHubError(f"tokens 文件包含空 token 或空 peer: {path}")
        if token in mapping:
            raise RelayHubError(f"tokens 文件包含重复 token: {path}")
        try:
            validate_peer_name(peer)
        except ValueError as e:
            raise RelayHubError(str(e)) from e
        mapping[token] = peer

    if not mapping:
        raise RelayHubError(f"tokens 文件中没有任何有效 token: {path}")
    return mapping


def authenticate_token(tokens: dict[str, str], provided: str | None) -> str | None:
    """常量时间比对所有 token，返回匹配的 peer 或 None。"""
    if not provided:
        return None
    provided_bytes = provided.encode("utf-8")
    matched: str | None = None
    for token, peer in tokens.items():
        if hmac.compare_digest(token.encode("utf-8"), provided_bytes):
            matched = peer
    return matched


def _atomic_write_text(path: str, text: str, mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".tmp-", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# 核心 Hub（SQLite + 长轮询 Cond）
# ---------------------------------------------------------------------------


class RelayHub:
    """线程安全的轻量消息中继核心。

    单个进程内的所有写操作与长轮询唤醒都通过同一把 ``threading.Condition``
    协调；SQLite 使用 WAL + busy_timeout，每个操作使用短连接。
    """

    def __init__(self, db_path: str, tokens: dict[str, str], *, clock=time.monotonic,
                 wall_clock=time.time, online_window=ONLINE_WINDOW_SECONDS):
        self.db_path = os.path.abspath(os.path.expanduser(str(db_path)))
        self.tokens = dict(tokens)
        self._clock = clock
        self._wall_clock = wall_clock
        self.online_window = float(online_window)
        self._observation_started_at = wall_clock()
        self._peer_activity = {}
        self.server: RelayHubHTTPServer | None = None
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._closing = False
        self._init_db()

    # ----- SQLite -----

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        parent = os.path.dirname(self.db_path) or "."
        os.makedirs(parent, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict:
        return {
            "seq": int(row["seq"]),
            "channel": row["channel"],
            "client_msg_id": row["client_msg_id"],
            "author_peer": row["author_peer"],
            "source_session": row["source_session"],
            "hop": int(row["hop"]),
            "body": row["body"],
            "created_at": float(row["created_at"]),
        }

    # ----- 内存在线/拉取观测：不写 SQLite、不把返回消息说成 session 交付 -----

    @staticmethod
    def _timestamp(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds") if value is not None else None

    def _activity(self, channel, peer):
        return self._peer_activity.setdefault((channel, peer), {
            "last_seen_at": None, "last_seen_mono": None,
            "last_poll_at": None, "last_poll_mono": None, "active_polls": 0,
            "reported_after_seq": None, "reported_after_seq_at": None,
            "last_returned_seq": None, "last_returned_at": None,
            "last_poll_completed_at": None,
            "last_post_seq": None, "last_post_at": None,
        })

    def observe_success(self, channel, peer):
        with self._lock:
            entry = self._activity(channel, peer)
            entry["last_seen_at"] = self._wall_clock()
            entry["last_seen_mono"] = self._clock()

    @contextlib.contextmanager
    def observe_poll(self, channel, peer, after_seq):
        # after_seq 是已鉴权客户端报告的消费游标，非 hub 推断，亦非端到端处理确认。
        with self._lock:
            entry = self._activity(channel, peer)
            now = self._wall_clock()
            entry["last_poll_at"] = now
            entry["last_poll_mono"] = self._clock()
            entry["active_polls"] += 1
            previous = entry["reported_after_seq"]
            entry["cursor_regressed"] = previous is not None and after_seq < previous
            entry["reported_after_seq"] = after_seq
            entry["reported_after_seq_at"] = now
        try:
            yield
        finally:
            with self._lock:
                entry["active_polls"] -= 1

    def observe_returned(self, channel, peer, messages):
        with self._lock:
            entry = self._activity(channel, peer)
            # 只记录完整写出响应的消息上界；空 poll 不冒充 latest_seq 已返回。
            if messages:
                seq = messages[-1]["seq"]
                if entry["last_returned_seq"] is None or seq >= entry["last_returned_seq"]:
                    entry["last_returned_seq"] = seq
                    entry["last_returned_at"] = self._wall_clock()
            entry["last_poll_completed_at"] = self._wall_clock()
            self.observe_success(channel, peer)

    def observe_post(self, channel, peer, seq):
        with self._lock:
            entry = self._activity(channel, peer)
            entry["last_post_seq"] = max(entry["last_post_seq"] or 0, seq)
            entry["last_post_at"] = self._wall_clock()
            # hub 已成功持久化，即使响应丢失，也只表示 hub 侧活动而非客户端确认。
            self.observe_success(channel, peer)

    def peer_status(self, channel, latest_seq):
        with self._lock:
            now = self._clock()
            names = sorted(set(self.tokens.values()) | {
                peer for ch, peer in self._peer_activity if ch == channel
            })
            peers = []
            for peer in names:
                entry = self._peer_activity.get((channel, peer), {})
                last_mono = entry.get("last_seen_mono")
                active = entry.get("active_polls", 0)
                age = max(0.0, now - last_mono) if last_mono is not None else None
                state = "online" if active > 0 or (age is not None and age <= self.online_window) else (
                    "offline" if age is not None else "unknown"
                )
                cursor = entry.get("reported_after_seq")
                peers.append({
                    "peer": peer, "state": state, "online": None if state == "unknown" else state == "online",
                    "last_seen_at": self._timestamp(entry.get("last_seen_at")),
                    "last_poll_at": self._timestamp(entry.get("last_poll_at")),
                    "active_polls": active,
                    "seconds_since_seen": age,
                    "offline_for_seconds": max(0.0, age - self.online_window) if state == "offline" else (0.0 if state == "online" else None),
                    "reported_after_seq": cursor,
                    "reported_after_seq_at": self._timestamp(entry.get("reported_after_seq_at")),
                    "cursor_regressed": entry.get("cursor_regressed", False),
                    "last_returned_seq": entry.get("last_returned_seq"),
                    "last_returned_at": self._timestamp(entry.get("last_returned_at")),
                    "last_poll_completed_at": self._timestamp(entry.get("last_poll_completed_at")),
                    "last_post_seq": entry.get("last_post_seq"),
                    "last_post_at": self._timestamp(entry.get("last_post_at")),
                    "seq_gap": max(0, latest_seq - cursor) if cursor is not None else None,
                    "cursor_ahead_of_channel": cursor > latest_seq if cursor is not None else None,
                })
            return {
                "storage": "memory", "started_at": self._timestamp(self._observation_started_at),
                "observed_at": self._timestamp(self._wall_clock()),
                "online_window_seconds": self.online_window, "peers": peers,
                "cursor_meaning": "客户端已鉴权 poll 报告的 after_seq；不是 session 成功处理确认",
                "seq_gap_meaning": "channel latest_seq 与报告游标的序号跨度；seq 全库递增、包含自身及其它频道，不是漏收条数",
                "restart_meaning": "hub 重启后内存观测重置；未再次出现的 peer/cursor 为 unknown",
            }

    # ----- 业务方法 -----

    def create_message(self, peer: str, channel: str, payload: dict) -> dict:
        """写入一条消息，按 client_msg_id 幂等去重；频道 paused 时抛出 ChannelPaused。"""
        if not isinstance(payload, dict):
            raise ValidationError("请求体必须是 JSON 对象")

        client_msg_id = payload.get("client_msg_id")
        if (
            not isinstance(client_msg_id, str)
            or not client_msg_id.strip()
            or len(client_msg_id) > MAX_CLIENT_MSG_ID_CHARS
        ):
            raise ValidationError(
                f"client_msg_id 必须是 1~{MAX_CLIENT_MSG_ID_CHARS} 字符的非空字符串"
            )
        client_msg_id = client_msg_id.strip()

        body = payload.get("body")
        if not isinstance(body, str) or body == "":
            raise ValidationError("body 必须是非空字符串")
        if len(body) > MAX_BODY_CHARS:
            raise ValidationError(f"body 过长（>{MAX_BODY_CHARS} 字符）")

        source_session = payload.get("source_session")
        if source_session is not None:
            if not isinstance(source_session, str) or len(source_session) > MAX_SOURCE_SESSION_CHARS:
                raise ValidationError(
                    f"source_session 必须是不超过 {MAX_SOURCE_SESSION_CHARS} 字符的字符串或 null"
                )
            source_session = source_session.strip() or None

        hop = payload.get("hop", 0)
        if isinstance(hop, bool) or not isinstance(hop, int) or hop < 0 or hop > 1_000_000:
            raise ValidationError("hop 必须是非负整数")

        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM messages WHERE client_msg_id = ?",
                    (client_msg_id,),
                ).fetchone()
                if existing is not None:
                    if existing["channel"] != channel:
                        conn.rollback()
                        raise ValidationError(
                            "client_msg_id 已在其他频道使用，不能跨频道复用"
                        )
                    conn.commit()
                    return {
                        "message": self._row_to_message(existing),
                        "duplicated": True,
                    }

                now = time.time()
                conn.execute(
                    "INSERT OR IGNORE INTO channels(channel, paused, updated_at) VALUES(?, 0, ?)",
                    (channel, now),
                )
                ch_row = conn.execute(
                    "SELECT paused FROM channels WHERE channel = ?", (channel,)
                ).fetchone()
                if ch_row is not None and int(ch_row["paused"]) != 0:
                    conn.rollback()
                    raise ChannelPaused(channel)

                cur = conn.execute(
                    "INSERT INTO messages(channel, client_msg_id, author_peer, "
                    "source_session, hop, body, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (channel, client_msg_id, peer, source_session, hop, body, now),
                )
                seq = int(cur.lastrowid)
                conn.commit()
                msg = {
                    "seq": seq,
                    "channel": channel,
                    "client_msg_id": client_msg_id,
                    "author_peer": peer,
                    "source_session": source_session,
                    "hop": hop,
                    "body": body,
                    "created_at": now,
                }
            except Exception:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._cond.notify_all()
            return {"message": msg, "duplicated": False}

    def _snapshot_for_poll(
        self, channel: str, after_seq: int, limit: int
    ) -> tuple[bool, int, list[sqlite3.Row]]:
        conn = self._connect()
        try:
            ch_row = conn.execute(
                "SELECT paused FROM channels WHERE channel = ?", (channel,)
            ).fetchone()
            paused = bool(ch_row is not None and int(ch_row["paused"]) != 0)
            last_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS last_seq FROM messages WHERE channel = ?",
                (channel,),
            ).fetchone()
            last_seq = int(last_row["last_seq"]) if last_row is not None else 0
            rows: list[sqlite3.Row] = []
            if not paused:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE channel = ? AND seq > ? "
                    "ORDER BY seq ASC LIMIT ?",
                    (channel, after_seq, limit),
                ).fetchall()
            return paused, last_seq, rows
        finally:
            conn.close()

    def get_messages(
        self, channel: str, after_seq: int = 0, wait: float = 0.0, limit: int = DEFAULT_LIST_LIMIT
    ) -> dict:
        """拉取 seq > after_seq 的消息，支持长轮询等待（上限 25s）。

        频道 paused 时立即返回空消息并带 paused=true（消息保留，恢复后再投递）。
        Hub 关闭时 notify_all 唤醒所有等待者并返回空结果，避免测试/进程退出挂住。
        """
        wait = max(0.0, min(float(wait), MAX_WAIT_SECONDS))
        limit = max(1, min(int(limit), MAX_LIST_LIMIT))
        deadline = time.monotonic() + wait

        with self._cond:
            while True:
                paused, last_seq, rows = self._snapshot_for_poll(channel, after_seq, limit)
                if self._closing:
                    return {
                        "channel": channel,
                        "messages": [],
                        "latest_seq": last_seq,
                        "paused": paused,
                        "closing": True,
                    }
                if paused:
                    return {
                        "channel": channel,
                        "messages": [],
                        "latest_seq": last_seq,
                        "paused": True,
                    }
                if rows:
                    messages = [self._row_to_message(r) for r in rows]
                    latest = max(last_seq, messages[-1]["seq"])
                    return {
                        "channel": channel,
                        "messages": messages,
                        "latest_seq": latest,
                        "paused": False,
                    }
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {
                        "channel": channel,
                        "messages": [],
                        "latest_seq": last_seq,
                        "paused": False,
                    }
                self._cond.wait(remaining)

    def set_paused(self, channel: str, paused: bool) -> dict:
        flag = 1 if paused else 0
        now = time.time()
        with self._cond:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO channels(channel, paused, updated_at) VALUES(?, ?, ?)",
                    (channel, flag, now),
                )
                conn.execute(
                    "UPDATE channels SET paused = ?, updated_at = ? WHERE channel = ?",
                    (flag, now, channel),
                )
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._cond.notify_all()
        return self.status(channel)

    def status(self, channel: str) -> dict:
        with self._lock:
            return self._status_locked(channel)

    def _status_locked(self, channel: str) -> dict:
        conn = self._connect()
        try:
            ch_row = conn.execute(
                "SELECT paused, updated_at FROM channels WHERE channel = ?", (channel,)
            ).fetchone()
            agg = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(seq), 0) AS last_seq "
                "FROM messages WHERE channel = ?",
                (channel,),
            ).fetchone()
            authored = conn.execute(
                "SELECT author_peer, COUNT(*) AS cnt, MAX(seq) AS last_seq "
                "FROM messages WHERE channel = ? GROUP BY author_peer", (channel,),
            ).fetchall()
            authored_by_peer = {row["author_peer"]: row for row in authored}
            observation = self.peer_status(channel, int(agg["last_seq"]) if agg is not None else 0)
            for peer in observation["peers"]:
                row = authored_by_peer.get(peer["peer"])
                peer["last_authored_seq"] = int(row["last_seq"]) if row is not None else None
                peer["authored_message_count"] = int(row["cnt"]) if row is not None else 0
                cursor = peer["reported_after_seq"]
                if cursor is None or peer["cursor_ahead_of_channel"]:
                    peer["unreported_by_author"] = None
                else:
                    counts = conn.execute(
                        "SELECT author_peer, COUNT(*) AS cnt FROM messages "
                        "WHERE channel = ? AND seq > ? AND author_peer != ? GROUP BY author_peer",
                        (channel, cursor, peer["peer"]),
                    ).fetchall()
                    peer["unreported_by_author"] = {row["author_peer"]: int(row["cnt"]) for row in counts}
            return {
                "channel": channel,
                "paused": bool(ch_row is not None and int(ch_row["paused"]) != 0),
                "updated_at": float(ch_row["updated_at"]) if ch_row is not None else 0.0,
                "message_count": int(agg["cnt"]) if agg is not None else 0,
                "last_seq": int(agg["last_seq"]) if agg is not None else 0,
                "peer_observation": observation,
            }
        finally:
            conn.close()

    def close(self) -> None:
        """停止 hub：唤醒所有长轮询等待者并关闭 HTTP 服务（可重复调用）。"""
        with self._cond:
            already_closing = self._closing
            self._closing = True
            server = self.server
            self.server = None
            self._cond.notify_all()
        if server is not None and not already_closing:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------


class RelayHubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, hub: RelayHub):
        self.hub = hub
        super().__init__(server_address, HubRequestHandler)

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001
        logger.debug("request error from %s", client_address, exc_info=True)


class HubRequestHandler(BaseHTTPRequestHandler):
    server_version = "OrcaSessionRelayHub/1.0"

    # ----- 基础 HTTP 工具 -----

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
        logger.debug("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, status: int, payload: dict, extra_headers: dict | None = None) -> bool:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            logger.debug("client disconnected before response was fully written")
            return False

    def _read_json_body(self) -> dict:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ApiError(411, "length_required", "Content-Length header is required")
        try:
            length = int(length_header)
        except ValueError as e:
            raise ApiError(400, "invalid_content_length", "invalid Content-Length") from e
        if length < 0:
            raise ApiError(400, "invalid_content_length", "negative Content-Length")
        if length > MAX_REQUEST_BYTES:
            raise ApiError(413, "payload_too_large", "request body too large")
        raw = self.rfile.read(length) if length else b""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise ApiError(400, "invalid_utf8", "request body must be UTF-8") from e
        if not text.strip():
            raise ApiError(400, "invalid_json", "request body must be a JSON object")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ApiError(400, "invalid_json", f"invalid JSON: {e}") from e
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_json", "request body must be a JSON object")
        return data

    def _authenticate(self, hub: RelayHub) -> str | None:
        header = self.headers.get("Authorization")
        if not header:
            return None
        parts = header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        if not token:
            return None
        return authenticate_token(hub.tokens, token)

    # ----- 路由 -----

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._send_json(405, {"ok": False, "error": "method_not_allowed", "message": "method not allowed"})

    def do_DELETE(self) -> None:  # noqa: N802
        self._send_json(405, {"ok": False, "error": "method_not_allowed", "message": "method not allowed"})

    def do_PATCH(self) -> None:  # noqa: N802
        self._send_json(405, {"ok": False, "error": "method_not_allowed", "message": "method not allowed"})

    def _dispatch(self, method: str) -> None:
        hub: RelayHub = self.server.hub  # type: ignore[attr-defined]
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if method == "GET" and path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "status": "ok",
                        "service": "orca-session-relay-hub",
                        "time": time.time(),
                    },
                )
                return

            peer = self._authenticate(hub)
            if peer is None:
                self._send_json(
                    401,
                    {
                        "ok": False,
                        "error": "unauthorized",
                        "message": "missing or invalid Bearer token",
                    },
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return

            parts = [unquote(p) for p in path.split("/") if p != ""]
            if len(parts) != 3 or parts[0] != "channels":
                raise ApiError(404, "not_found", f"unknown path: {path}")

            channel = parts[1]
            action = parts[2]
            if not CHANNEL_RE.match(channel):
                raise ApiError(
                    400,
                    "invalid_channel",
                    "channel 只允许字母、数字、下划线、点和连字符，长度 1~128",
                )

            if method == "GET" and action == "messages":
                after_seq = self._parse_int_query(query, "after_seq", 0, minimum=0)
                limit = self._parse_int_query(query, "limit", DEFAULT_LIST_LIMIT, minimum=1)
                wait = self._parse_float_query(query, "wait", 0.0, minimum=0.0)
                with hub.observe_poll(channel, peer, after_seq):
                    result = hub.get_messages(channel, after_seq=after_seq, wait=wait, limit=limit)
                    if self._send_json(200, {"ok": True, **result}):
                        hub.observe_returned(channel, peer, result["messages"])
                return

            if method == "GET" and action == "status":
                result = hub.status(channel)
                if self._send_json(200, {"ok": True, **result}):
                    hub.observe_success(channel, peer)
                return

            if method == "POST" and action == "messages":
                payload = self._read_json_body()
                # 强制使用 token 映射出的 peer，忽略客户端伪造的 author_peer
                try:
                    result = hub.create_message(peer, channel, payload)
                except ChannelPaused as e:
                    self._send_json(
                        409,
                        {
                            "ok": False,
                            "error": "channel_paused",
                            "channel": e.channel,
                            "message": f"channel {e.channel!r} 已暂停，请先 resume",
                        },
                    )
                    return
                except ValidationError as e:
                    raise ApiError(400, "invalid_request", str(e)) from e
                if result["message"]["author_peer"] == peer:
                    hub.observe_post(channel, peer, result["message"]["seq"])
                else:
                    hub.observe_success(channel, peer)
                status = 200 if result["duplicated"] else 201
                self._send_json(
                    status,
                    {
                        "ok": True,
                        "duplicated": result["duplicated"],
                        "message": result["message"],
                    },
                )
                return

            if method == "POST" and action in ("pause", "resume"):
                # 可选校验请求体，但不强制要求 body
                st = hub.set_paused(channel, paused=(action == "pause"))
                if self._send_json(200, {"ok": True, **st}):
                    hub.observe_success(channel, peer)
                return

            raise ApiError(404, "not_found", f"unknown route: {method} {path}")

        except ApiError as e:
            self._send_json(
                e.status, {"ok": False, "error": e.error, "message": e.message}
            )
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("client disconnected during request")
        except Exception:
            logger.exception("unhandled hub error for %s %s", method, self.path)
            self._send_json(
                500,
                {
                    "ok": False,
                    "error": "internal_error",
                    "message": "internal server error",
                },
            )

    @staticmethod
    def _parse_int_query(query: dict, name: str, default: int, minimum: int) -> int:
        values = query.get(name)
        if not values:
            return default
        try:
            value = int(values[-1])
        except ValueError as e:
            raise ApiError(400, "invalid_query", f"query parameter {name!r} must be an integer") from e
        if value < minimum:
            raise ApiError(400, "invalid_query", f"query parameter {name!r} must be >= {minimum}")
        return value

    @staticmethod
    def _parse_float_query(query: dict, name: str, default: float, minimum: float) -> float:
        values = query.get(name)
        if not values:
            return default
        try:
            value = float(values[-1])
        except ValueError as e:
            raise ApiError(400, "invalid_query", f"query parameter {name!r} must be a number") from e
        if not math.isfinite(value) or value < minimum:
            raise ApiError(400, "invalid_query", f"query parameter {name!r} must be finite and >= {minimum}")
        return value


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_init_tokens(args: argparse.Namespace) -> int:
    peers: list[str] = []
    for p in args.peer or []:
        peers.append(p)
    if args.peers:
        for p in args.peers.split(","):
            if p.strip():
                peers.append(p.strip())

    cleaned: list[str] = []
    seen: set[str] = set()
    for p in peers:
        try:
            validate_peer_name(p)
        except ValueError as e:
            print(f"错误: {e}", file=sys.stderr)
            return 1
        if p not in seen:
            seen.add(p)
            cleaned.append(p)
    if not cleaned:
        print("错误: 请至少指定一个 peer（--peer NAME 或 --peers a,b）", file=sys.stderr)
        return 2

    out_path = os.path.abspath(os.path.expanduser(args.out))
    if os.path.exists(out_path) and not args.force:
        print(
            f"错误: {out_path} 已存在；如确需重新生成请加 --force（旧 token 将立即失效）",
            file=sys.stderr,
        )
        return 1

    token_to_peer: dict[str, str] = {}
    used: set[str] = set()
    for peer in cleaned:
        tok = secrets.token_urlsafe(32)
        while tok in used:
            tok = secrets.token_urlsafe(32)
        used.add(tok)
        token_to_peer[tok] = peer

    ordered = dict(sorted(token_to_peer.items(), key=lambda kv: kv[1]))
    payload = {
        "version": 1,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tokens": ordered,
    }
    _atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", 0o600)
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass

    print(f"已生成 tokens 文件: {out_path}（权限 0600）")
    print("请把对应 token 分别安全发给各自本机，不要提交到仓库或写入群聊记录：")
    for tok, peer in ordered.items():
        print(f"  - {peer}: {tok}")
    print("启动 hub 时通过 --tokens-file 指向该文件；若 hub 已在运行，需重启后生效。")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    db_path = os.path.abspath(os.path.expanduser(args.db))
    tokens_file = os.path.abspath(os.path.expanduser(args.tokens_file))
    try:
        tokens = load_tokens_file(tokens_file)
    except RelayHubError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1

    try:
        st_mode = os.stat(tokens_file).st_mode & 0o777
        if st_mode & 0o077:
            logger.warning(
                "tokens 文件 %s 权限为 %o，建议执行 chmod 600", tokens_file, st_mode
            )
    except OSError:
        pass

    host = args.host
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if not loopback:
        logger.warning(
            "正在绑定非回环地址 %s；请确认已通过防火墙与强 Token 保护（推荐保持 127.0.0.1 + SSH -L）",
            host,
        )

    try:
        hub = RelayHub(db_path, tokens)
    except (RelayHubError, sqlite3.Error, OSError) as e:
        print(f"错误: 初始化数据库失败: {e}", file=sys.stderr)
        return 1

    try:
        server = RelayHubHTTPServer((host, args.port), hub)
    except OSError as e:
        print(f"错误: 绑定 {host}:{args.port} 失败: {e}", file=sys.stderr)
        return 1
    hub.server = server

    actual_host, actual_port = server.server_address[0], server.server_address[1]
    if args.port_file:
        port_file = os.path.abspath(os.path.expanduser(args.port_file))
        try:
            _atomic_write_text(port_file, f"{actual_port}\n", 0o644)
        except OSError as e:
            print(f"错误: 写入 port 文件失败 {port_file}: {e}", file=sys.stderr)
            hub.close()
            return 1

    logger.info(
        "hub starting on http://%s:%s db=%s tokens=%s",
        actual_host,
        actual_port,
        db_path,
        sorted(set(tokens.values())),
    )
    print(
        f"orca-session-relay hub listening on http://{actual_host}:{actual_port} "
        f"(db={db_path}, peers={sorted(set(tokens.values()))})",
        flush=True,
    )

    stop_event = threading.Event()

    def _on_signal(signum, frame) -> None:  # noqa: ANN001, ARG001
        stop_event.set()

    try:
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)
    except (ValueError, OSError):
        pass

    loop_thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
    )
    loop_thread.start()
    try:
        while not stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        hub.close()
        loop_thread.join(timeout=5.0)
        print("hub stopped", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="relay_hub.py",
        description="orca-session-relay 中继端（纯消息中继 + SQLite 持久化，默认仅监听 127.0.0.1）",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    serve = sub.add_parser(
        "serve",
        help="启动中继 HTTP 服务（默认 127.0.0.1:18765）",
    )
    serve.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 127.0.0.1）")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口（默认 18765，0 表示随机端口）")
    serve.add_argument("--db", default=DEFAULT_DB, help=f"SQLite 数据库路径（默认 {DEFAULT_DB}）")
    serve.add_argument(
        "--tokens-file",
        default=DEFAULT_TOKENS_FILE,
        help=f"token -> peer 映射 JSON 文件（默认 {DEFAULT_TOKENS_FILE}）",
    )
    serve.add_argument(
        "--port-file",
        default=None,
        help="启动后把实际监听端口写入该文件（便于 --port 0 时发现端口）",
    )
    serve.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    serve.set_defaults(func=cmd_serve)

    init_tokens = sub.add_parser(
        "init-tokens",
        help="生成双人/多人随机 Token 配置文件（0600 权限）",
    )
    init_tokens.add_argument("--out", default=DEFAULT_TOKENS_FILE, help=f"输出路径（默认 {DEFAULT_TOKENS_FILE}）")
    init_tokens.add_argument("--peer", action="append", default=[], help="peer 名称，可重复指定")
    init_tokens.add_argument("--peers", default=None, help="逗号分隔的 peer 名称列表")
    init_tokens.add_argument("--force", action="store_true", help="覆盖已存在的 tokens 文件")
    init_tokens.set_defaults(func=cmd_init_tokens)

    return parser


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(bool(getattr(args, "verbose", False)))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
