#!/usr/bin/env python3
"""orca-session-relay 本机桥接端（运行在每个人自己的机器上）。

职责边界：
- 只操作本地配置中显式绑定的 kind == "chat" 的 orca_session_id；
- 出站：本机人类触发的新助手回复 -> relay-host hub（支持 auto / prefix 模式、内容哈希去重）；
- 入站：relay-host hub 中对端消息 -> 注入本地 Session -> 等待完成 -> 自由回传对端回复（NO_REPLY 自然收敛）；
- 每 Session 严格串行锁，Bridge 注入后的回复在释放锁前更新游标，防止出站回环重复发送。

纯 Python 3 标准库实现，无第三方依赖。
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import http.client
import json
import logging
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

from relay_runtime import ProcessLease, RetryBackoff, install_stop_signals, restore_signals

try:
    import fcntl
except ImportError:  # pragma: no cover - 目标环境为 POSIX
    fcntl = None  # type: ignore[assignment]

DEFAULT_CONFIG_PATH = "~/.orca-relay/config.json"
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_WAIT_TIMEOUT = 600.0
DEFAULT_TOTAL_WAIT = 3600.0
DEFAULT_PREFIX = ">>sync"
NO_REPLY = "NO_REPLY"
SESSION_PREFIX = "orca_session_id:"
ORCA_READ_LIMIT = 100
MAX_HUB_LONG_POLL = 25.0
SENT_HASH_LIMIT = 100
MAX_INJECT_ATTEMPTS = 3
ERROR_LOG_THROTTLE_SECONDS = 10.0
DIAGNOSTIC_INTERVAL_SECONDS = 60.0

NETWORK_ERRNOS = {
    errno.ECONNABORTED, errno.ECONNREFUSED, errno.ECONNRESET, errno.EPIPE,
    errno.ENETDOWN, errno.ENETRESET, errno.ENETUNREACH, errno.EHOSTUNREACH,
    errno.ETIMEDOUT,
}


def is_transient_hub_error(exc) -> bool:
    """HTTPError 继承 URLError；必须先判 HTTP，再解包网络 reason，不能兜底所有 OSError。"""
    if isinstance(exc, HubHttpError):
        return exc.status_code == 429 or 500 <= exc.status_code <= 599
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code <= 599
    if isinstance(exc, HubConnectionError):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, BaseException):
            return is_transient_hub_error(reason)
        # urllib 也接受字符串 reason；只接受明确网络错误，不能吞掉无效 URL/证书等。
        return isinstance(reason, str) and reason.strip().lower() in {
            "timed out", "connection timed out", "connection reset by peer",
            "connection refused", "connection aborted", "network is unreachable",
            "remote end closed connection without response", "broken pipe",
        }
    if isinstance(exc, (http.client.RemoteDisconnected, http.client.IncompleteRead,
                        ConnectionError, TimeoutError)):
        return True
    # DNS 临时失败可恢复；证书校验、无效 URL、文件权限等不属于网络瞬断。
    import socket
    if isinstance(exc, socket.gaierror):
        return exc.errno == socket.EAI_AGAIN
    return isinstance(exc, OSError) and exc.errno in NETWORK_ERRNOS

INJECT_CLOSING_HINT = (
    "（你可以自由处理、追问或回复；若已达成共识且无需对方继续响应，"
    "仅回复 NO_REPLY 即可结束本轮互通。）"
)
INJECT_HEADER_PREFIX = "[Peer Session · from="

CHANNEL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
PEER_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

logger = logging.getLogger("orca-relay")


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class RelayError(Exception):
    """Bridge 通用错误。"""


class ConfigError(RelayError):
    """配置/状态/参数错误。"""


class HubError(RelayError):
    """Hub 调用失败。"""


class HubConnectionError(HubError):
    """可重试的网络断连；不包含配置、协议或本地读写失败。"""


class HubProtocolError(HubError):
    """响应损坏或与消息契约不符，不按网络瞬断重试。"""


class HubHttpError(HubError):
    """Hub 返回了 HTTP 错误状态码。"""

    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self.payload = payload if isinstance(payload, dict) else {}
        error = self.payload.get("error") or "http_error"
        message = self.payload.get("message") or ""
        detail = f"{error}: {message}" if message else str(error)
        super().__init__(f"hub HTTP {status_code}: {detail}")


class OrcaError(RelayError):
    """调用本机 orca CLI 失败。"""

    def __init__(self, message, *, error_code=None, error_data=None):
        super().__init__(message)
        self.error_code = error_code
        self.error_data = error_data if isinstance(error_data, dict) else {}


UNCERTAIN_SEND_ERROR_CODES = {
    "runtime_timeout",
    "runtime_unavailable",
    "operation_unknown",
}
UUID_TEXT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
RETRY_HINT_RE = re.compile(
    r"--retry-request\s+([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)


# ---------------------------------------------------------------------------
# 纯函数工具
# ---------------------------------------------------------------------------


def session_key(raw) -> str:
    """把 orca_session_id:<uuid> 或裸 uuid 归一化为小写裸 uuid；非 uuid 则返回小写去前缀文本。"""
    if raw is None:
        return ""
    s = str(raw).strip()
    if s.lower().startswith(SESSION_PREFIX):
        s = s[len(SESSION_PREFIX):]
    s = s.strip().lower()
    try:
        return str(uuid.UUID(s))
    except (ValueError, AttributeError, TypeError):
        return s


def normalize_session_id(raw) -> str:
    """严格校验并归一化为 orca_session_id:<lowercase-uuid>。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError("orca session id 不能为空")
    key = session_key(raw)
    try:
        canonical = str(uuid.UUID(key))
    except (ValueError, AttributeError, TypeError):
        raise ConfigError(
            f"无效的 orca session id: {raw!r}（需要 orca_session_id:<uuid> 或 <uuid>）"
        ) from None
    return SESSION_PREFIX + canonical


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_no_reply(text) -> bool:
    return isinstance(text, str) and text.strip() == NO_REPLY


def retry_request_id(channel: str, seq: int) -> str:
    """确定性 uuid5(channel, seq)。

    注意：真实 `orca agent send --retry-request <id>` 是**只重放**语义（回放已有
    requestId 的 send 回执，不会首次发送），因此首次注入不能携带该参数；本函数
    仅保留作本地确定性标识/历史兼容，不再作为首次发送的 --retry-request 使用。
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"orca-relay:{channel}:{seq}"))


def extract_replay_request_id(err) -> str | None:
    """从不确定的 orca agent send 错误中提取可 --retry-request 重放的 requestId。"""
    code = getattr(err, "error_code", None)
    data = getattr(err, "error_data", None) or {}
    message = getattr(err, "message", None) or str(err or "")
    hint = None
    match = RETRY_HINT_RE.search(message)
    if match:
        hint = match.group(1)
    if hint is None and isinstance(data, dict):
        candidate = data.get("requestId")
        if isinstance(candidate, str) and UUID_TEXT_RE.match(candidate):
            hint = candidate
    if hint is None:
        return None
    # 仅在结果不确定（chaos/超时/未知）或 CLI 明确给出 --retry-request 指引时才重放
    if code not in UNCERTAIN_SEND_ERROR_CODES and "--retry-request" not in message:
        return None
    return hint


def outbound_client_msg_id(channel: str, session: str, updated_at: int, body_hash: str) -> str:
    raw = f"orca-relay:out:{channel}:{session}:{updated_at}:{body_hash}"
    return "out-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


def inbound_reply_client_msg_id(channel: str, seq: int, peer: str) -> str:
    raw = f"orca-relay:{channel}:{seq}:{peer}:reply"
    return "hop-" + str(uuid.uuid5(uuid.NAMESPACE_URL, raw))


def build_injection_payload(author_peer: str, channel: str, body: str) -> str:
    header = f"{INJECT_HEADER_PREFIX}{author_peer} · channel={channel}]"
    return f"{header}\n{INJECT_CLOSING_HINT}\n\n{body}"


def is_injected_user_text(text) -> bool:
    """判断一条 user 消息是否由本 Bridge 注入（用于出站防回声兜底）。"""
    return isinstance(text, str) and text.lstrip().startswith(INJECT_HEADER_PREFIX)


def extract_latest_messages(entries) -> tuple[str, str, bool]:
    """从 entries（按时间正序）提取最新 assistant / user 文本。

    返回 (latest_assistant, latest_user, has_assistant_entry)。
    entries 中混排 tool entry 与 message entry；若 100 条窗口内没有任何 assistant
    message，has_assistant_entry 为 False，调用方回退到 lastAssistantMessage。
    """
    latest_assistant = ""
    latest_user = ""
    found_assistant = False
    found_user = False
    if isinstance(entries, list):
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            if entry.get("kind") != "message":
                continue
            role = entry.get("role")
            text = entry.get("text")
            if not isinstance(text, str):
                text = "" if text is None else str(text)
            if role == "assistant" and not found_assistant:
                latest_assistant = text
                found_assistant = True
            elif role == "user" and not found_user:
                latest_user = text
                found_user = True
            if found_assistant and found_user:
                break
    return latest_assistant, latest_user, found_assistant


def find_agent(agents, session: str):
    key = session_key(session)
    for agent in agents or []:
        if not isinstance(agent, dict):
            continue
        sid = (
            agent.get("orcaSessionId")
            or agent.get("orca_session_id")
            or agent.get("sessionId")
        )
        if session_key(sid) == key:
            return agent
    return None


def parse_wait_payload(res: dict) -> tuple[str | None, str | None, dict]:
    """解析真实 orca agent wait --json 的 result 字段。

    真实字段（orca agent wait --json）：
    {"ok": true, "result": {"requestId": ..., "orcaSessionId": ...,
      "status": "done|timed_out|unproven|fenced|refused", "outcome": "success|...",
      "turn": "own|shared", "stage": "queued|submitted|turn_running", "reason": ...}}
    仅 `status=done` 且 `outcome=success` 时才算该轮真正得到回答。
    """
    data = res.get("data") if isinstance(res, dict) else None
    result = (
        data.get("result")
        if isinstance(data, dict) and isinstance(data.get("result"), dict)
        else {}
    )
    status = result.get("status")
    if status is None:
        status = result.get("state")  # 兼容旧 mock 的 state 字段
    outcome = result.get("outcome")
    return status, outcome, result


def validate_channel(channel: str) -> str:
    if not isinstance(channel, str) or not CHANNEL_RE.match(channel):
        raise ConfigError(
            f"非法 channel 名称 {channel!r}：只允许字母、数字、下划线、点和连字符，长度 1~128"
        )
    return channel


def validate_binding(channel: str, binding: dict) -> dict:
    validate_channel(channel)
    if not isinstance(binding, dict):
        raise ConfigError(f"通道 {channel} 的绑定配置必须是对象")
    session = normalize_session_id(binding.get("session"))
    mode = binding.get("mode", "auto")
    if mode not in ("auto", "prefix"):
        raise ConfigError(f"通道 {channel} 的 mode 必须是 auto 或 prefix，当前为 {mode!r}")
    prefix = binding.get("prefix", DEFAULT_PREFIX)
    if prefix is None:
        prefix = DEFAULT_PREFIX
    if not isinstance(prefix, str) or not prefix:
        raise ConfigError(f"通道 {channel} 的 prefix 必须是非空字符串")
    max_hops = binding.get("max_hops", 0)
    if isinstance(max_hops, bool) or not isinstance(max_hops, int) or max_hops < 0:
        raise ConfigError(f"通道 {channel} 的 max_hops 必须是非负整数，当前为 {max_hops!r}")
    return {
        "session": session,
        "mode": mode,
        "prefix": prefix,
        "max_hops": max_hops,
    }


# ---------------------------------------------------------------------------
# 路径与原子写入
# ---------------------------------------------------------------------------


def resolve_config_path(cli_value: str | None = None) -> str:
    raw = cli_value or os.environ.get("ORCA_RELAY_CONFIG") or DEFAULT_CONFIG_PATH
    return os.path.abspath(os.path.expanduser(raw))


def resolve_state_path(config_path: str, cli_value: str | None = None) -> str:
    if cli_value:
        return os.path.abspath(os.path.expanduser(cli_value))
    return os.path.join(os.path.dirname(config_path), "state.json")


def atomic_write_text(path: str, text: str, mode: int = 0o600) -> None:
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
# 配置与状态
# ---------------------------------------------------------------------------


def load_config(path: str, required: bool = True) -> dict | None:
    if not os.path.exists(path):
        if required:
            raise ConfigError(f"未找到配置文件 {path}，请先运行 init")
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except OSError as e:
        raise ConfigError(f"读取配置文件失败 {path}: {e}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"配置文件不是合法 JSON {path}: {e}") from e
    if not isinstance(cfg, dict):
        raise ConfigError(f"配置文件必须是 JSON 对象: {path}")

    for field in ("hub_url", "peer", "token_env"):
        value = cfg.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"配置文件缺少字段 {field}: {path}")
    hub_url = cfg["hub_url"].strip().rstrip("/")
    if not hub_url.startswith(("http://", "https://")):
        raise ConfigError("hub_url 必须以 http:// 或 https:// 开头")
    peer = cfg["peer"].strip()
    if not PEER_NAME_RE.match(peer):
        raise ConfigError(f"非法 peer 名称 {peer!r}")
    token_env = cfg["token_env"].strip()
    if not ENV_NAME_RE.match(token_env):
        raise ConfigError(f"非法 token_env 环境变量名 {token_env!r}")
    cfg["hub_url"] = hub_url
    cfg["peer"] = peer
    cfg["token_env"] = token_env

    channels = cfg.get("channels")
    if channels is None:
        channels = {}
    if not isinstance(channels, dict):
        raise ConfigError(f"配置文件 channels 必须是对象: {path}")
    normalized_channels: dict[str, dict] = {}
    for name, binding in channels.items():
        normalized_channels[name] = validate_binding(name, binding)
    cfg["channels"] = normalized_channels
    return cfg


def save_config(path: str, cfg: dict) -> None:
    atomic_write_text(
        path,
        json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        0o600,
    )


def new_channel_state(
    binding: dict,
    updated_at: int = 0,
    assistant_hash: str = "",
    applied_seq: int = 0,
    cursor_initialized: bool = True,
    bound_at: float | None = None,
) -> dict:
    return {
        "session": binding["session"],
        "bound_at": bound_at if bound_at is not None else time.time(),
        "last_updated_at": int(updated_at or 0),
        "last_assistant_hash": assistant_hash or "",
        "last_applied_seq": int(applied_seq or 0),
        "sent_hashes": [],
        "pending_outbox": [],
        "inject_requests": {},
        "paused": False,
        "cursor_initialized": bool(cursor_initialized),
    }


def _normalize_inject_requests(raw) -> dict:
    out: dict[str, dict] = {}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise ConfigError("inject_requests 必须是对象，拒绝丢弃已有回执")
    for key, value in raw.items():
        if not str(key).isdigit() or not isinstance(value, dict):
            raise ConfigError("inject_requests 存在损坏条目，拒绝重新 send")
        request_id = value.get("request_id")
        payload_hash = value.get("payload_hash")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ConfigError("inject_requests 缺少已发送 request_id，拒绝丢弃已有回执")
        if not isinstance(payload_hash, str) or not payload_hash:
            raise ConfigError("inject_requests 缺少 payload_hash，拒绝丢弃/重发已有回执")
        out[str(int(key))] = {
            "request_id": request_id.strip(),
            "payload_hash": payload_hash,
            "recorded_at": value.get("recorded_at"),
        }
    if len(out) > 20:
        keep = sorted(out.keys(), key=lambda x: int(x))[-20:]
        out = {k: out[k] for k in keep}
    return out


def normalize_channel_state(ch: dict, binding: dict) -> dict:
    if not isinstance(ch, dict):
        raise ConfigError("channel state 必须是对象")
    for field in ("pending_outbox", "sent_hashes"):
        if field in ch and not isinstance(ch[field], list):
            raise ConfigError(f"channel state 的 {field} 必须是数组，不丢弃损坏队列")
    for field in ("last_applied_seq", "last_updated_at"):
        value = ch.get(field, 0)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            raise ConfigError(f"channel state 的 {field} 必须是非负整数")
    out = {
        "session": binding["session"],
        "bound_at": ch.get("bound_at") or time.time(),
        "last_updated_at": int(ch.get("last_updated_at") or 0),
        "last_assistant_hash": ch.get("last_assistant_hash") or "",
        "last_applied_seq": int(ch.get("last_applied_seq") or 0),
        "sent_hashes": list(ch.get("sent_hashes") or [])[-SENT_HASH_LIMIT:],
        "pending_outbox": list(ch.get("pending_outbox") or []),
        "inject_requests": _normalize_inject_requests(ch.get("inject_requests")),
        "paused": bool(ch.get("paused")),
        "cursor_initialized": bool(ch.get("cursor_initialized", True)),
    }
    ch.update(out)
    return ch


class StateStore:
    """state.json 读写：进程内锁 + 跨进程 flock + 原子替换。"""

    def __init__(self, state_path: str):
        self.path = os.path.abspath(state_path)
        self.lock_path = self.path + ".lock"
        self._tlock = threading.RLock()

    @contextlib.contextmanager
    def _file_lock(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        if fcntl is None:  # pragma: no cover
            yield
            return
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_unlocked(self) -> dict:
        if not os.path.exists(self.path):
            return {"version": 1, "channels": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise ConfigError(f"读取状态文件失败 {self.path}: {e}") from e
        if not isinstance(data, dict):
            raise ConfigError(f"状态文件必须是 JSON 对象: {self.path}")
        if "channels" not in data:
            data["channels"] = {}
        elif not isinstance(data["channels"], dict):
            raise ConfigError(f"状态文件 channels 不是对象，拒绝覆盖损坏状态: {self.path}")
        data.setdefault("version", 1)
        return data

    def _write_unlocked(self, state: dict) -> None:
        atomic_write_text(
            self.path,
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            0o600,
        )

    def read(self) -> dict:
        with self._tlock:
            with self._file_lock():
                return self._read_unlocked()

    def update(self, mutator):
        with self._tlock:
            with self._file_lock():
                state = self._read_unlocked()
                result = mutator(state)
                self._write_unlocked(state)
                return result

    def ensure_exists(self) -> None:
        with self._tlock:
            with self._file_lock():
                if not os.path.exists(self.path):
                    self._write_unlocked({"version": 1, "channels": {}})

    def set_channel(self, channel: str, data: dict) -> None:
        def mutator(state: dict):
            state.setdefault("channels", {})[channel] = data
            return data

        self.update(mutator)

    def mutate_channel(self, channel: str, fn):
        def mutator(state: dict):
            ch = state.setdefault("channels", {}).get(channel)
            if ch is None:
                return None
            return fn(ch)

        return self.update(mutator)


# ---------------------------------------------------------------------------
# 本机 orca CLI 封装
# ---------------------------------------------------------------------------


def _orca_error_message(code: int, data, stderr: str, stdout: str) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if err is None and isinstance(data.get("result"), dict):
            err = data["result"].get("error")
        if isinstance(err, dict):
            err = err.get("message") or json.dumps(err, ensure_ascii=False)
        if err:
            return f"{err} (exit {code})"
    detail = (stderr or "").strip() or (stdout or "").strip()
    if detail:
        return f"{detail[:400]} (exit {code})"
    return f"exit {code}"


class OrcaClient:
    """通过 ORCA_CLI_COMMAND（默认 orca）调用本机 Orca CLI；只回收本实例创建的 child。"""

    def __init__(self, command: str | None = None, stop_event=None):
        raw = command if command is not None else os.environ.get("ORCA_CLI_COMMAND") or "orca"
        self.raw_command = raw
        self.command = self._parse_command(raw)
        self.stop_event = stop_event

    def with_stop_event(self, stop_event):
        return OrcaClient(self.raw_command, stop_event=stop_event)

    @staticmethod
    def _parse_command(raw: str) -> list[str]:
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigError("ORCA_CLI_COMMAND 不能为空")
        raw = raw.strip()
        if os.path.exists(raw):
            return [raw]
        try:
            parts = shlex.split(raw)
        except ValueError as e:
            raise ConfigError(f"无法解析 ORCA_CLI_COMMAND {raw!r}: {e}") from e
        if not parts:
            raise ConfigError("ORCA_CLI_COMMAND 不能为空")
        return parts

    def _run(self, args: list[str], timeout: float = 60.0):
        cmd = self.command + list(args)
        proc = None
        try:
            if self.stop_event is not None and self.stop_event.is_set():
                raise OrcaError("orca 调用已停止")
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + timeout
            while True:
                if self.stop_event is not None and self.stop_event.is_set():
                    raise OrcaError("orca 调用被停止事件中断")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    stdout, stderr = proc.communicate(timeout=min(0.1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except FileNotFoundError as e:
            raise ConfigError(f"无法执行 orca 命令 {' '.join(self.command)}: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise OrcaError(f"orca 命令超时（{timeout:.0f}s）: agent {args[1] if len(args) > 1 else '?'}") from e
        except OSError as e:
            raise ConfigError(f"无法执行 orca 命令 {' '.join(self.command)}: {e}") from e
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.communicate(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                for handle in (proc.stdout, proc.stderr):
                    if handle is not None:
                        handle.close()
        stdout = (stdout or "").strip()
        stderr = (stderr or "").strip()
        data = None
        if stdout:
            try:
                data = json.loads(stdout)
            except json.JSONDecodeError:
                data = None
        return proc.returncode, data, stderr, stdout

    def list_agents(self) -> list[dict]:
        code, data, stderr, stdout = self._run(["agent", "list", "--json"])
        if code != 0 or not isinstance(data, dict) or data.get("ok") is False:
            raise OrcaError(f"orca agent list 失败: {_orca_error_message(code, data, stderr, stdout)}")
        result = data.get("result")
        agents = result.get("agents") if isinstance(result, dict) else None
        if not isinstance(agents, list):
            raise OrcaError("orca agent list 响应缺少 result.agents")
        return agents

    def read_session(self, session: str, limit: int = ORCA_READ_LIMIT) -> dict:
        limit = max(1, min(int(limit), ORCA_READ_LIMIT))
        code, data, stderr, stdout = self._run(
            ["agent", "read", session, "--limit", str(limit), "--json"]
        )
        if code != 0 or not isinstance(data, dict) or data.get("ok") is False:
            raise OrcaError(f"orca agent read 失败: {_orca_error_message(code, data, stderr, stdout)}")
        result = data.get("result")
        if not isinstance(result, dict):
            result = {}
        entries = result.get("entries")
        if not isinstance(entries, list):
            entries = []
        return {
            "state": result.get("state"),
            "entries": entries,
            "kind": result.get("kind"),
            "orca_session_id": result.get("orcaSessionId"),
            "limited": bool(result.get("limited")),
        }

    def send(self, session: str, text: str, retry_request: str | None = None) -> dict:
        args = ["agent", "send", session, text]
        if retry_request is not None and str(retry_request).strip():
            # 真实 Orca CLI 的 --retry-request 是**只重放**语义：必须传入之前
            # `orca agent send --json` 回执里的 UUID；首次发送不能携带该参数。
            retry_request = str(retry_request).strip()
            if not UUID_TEXT_RE.match(retry_request):
                raise OrcaError(
                    f"--retry-request 必须是 Orca 回执中的 UUID，当前为 {retry_request!r}"
                )
            args += ["--retry-request", retry_request]
        args.append("--json")
        code, data, stderr, stdout = self._run(args, timeout=120.0)
        if code != 0 or not isinstance(data, dict) or data.get("ok") is False:
            err = (
                data.get("error")
                if isinstance(data, dict) and isinstance(data.get("error"), dict)
                else {}
            )
            raise OrcaError(
                f"orca agent send 失败: {_orca_error_message(code, data, stderr, stdout)}",
                error_code=err.get("code"),
                error_data=err.get("data"),
            )
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
        mutation = result.get("mutation") if isinstance(result.get("mutation"), dict) else {}
        status_value = result.get("status")
        if status_value is not None and status_value != "accepted":
            raise OrcaError(f"orca agent send 返回非 accepted 状态: {status_value!r}: {stdout[:300]}")
        # 真实 CLI（orca agent send --json）把 request ID 放在 result.receipt.requestId
        # 与 result.mutation.requestId；旧 mock/兼容格式放在 result.requestId 或顶层。
        request_id = (
            result.get("requestId")
            or result.get("request_id")
            or receipt.get("requestId")
            or receipt.get("request_id")
            or mutation.get("requestId")
            or mutation.get("request_id")
            or data.get("requestId")
            or data.get("request_id")
        )
        if not request_id:
            raise OrcaError(f"orca agent send 响应缺少 requestId: {stdout[:300]}")
        return {
            "request_id": str(request_id),
            "raw": data,
            "replayed": bool(mutation.get("replayed")),
        }

    def wait(self, request_id: str, timeout_sec: float = DEFAULT_WAIT_TIMEOUT) -> dict:
        timeout_sec = int(max(1, min(float(timeout_sec), 600.0)))
        code, data, stderr, stdout = self._run(
            ["agent", "wait", request_id, "--timeout", str(timeout_sec), "--json"],
            timeout=timeout_sec + 20.0,
        )
        return {
            "exit_code": code,
            "data": data,
            "stderr": stderr,
            "stdout": stdout,
        }


# ---------------------------------------------------------------------------
# Hub HTTP 客户端
# ---------------------------------------------------------------------------


class HubClient:
    def __init__(self, base_url: str, token: str, peer: str, stop_event=None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.peer = peer
        self.stop_event = stop_event
        self._socket_lock = threading.Lock()
        self._socket = None

    def cancel(self):
        """shutdown 只作用于本实例请求的 socket，使正在等待的长轮询立即返回。"""
        import socket
        with self._socket_lock:
            sock = self._socket
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _check_stopped(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise HubConnectionError("hub 请求已停止")

    @classmethod
    def from_config(cls, cfg: dict) -> "HubClient":
        token_env = cfg.get("token_env") or ""
        token = os.environ.get(token_env)
        if not token:
            raise ConfigError(
                f"环境变量 {token_env} 未设置，无法获取 hub token（请先 export {token_env}=<你的 token>）"
            )
        return cls(cfg["hub_url"], token.strip(), cfg["peer"])

    def _open(self, request, timeout):
        client = self

        class TrackedConnection:
            def connect(connection):
                client._check_stopped()
                original_timeout = connection.timeout
                connection.timeout = min(original_timeout, 5.0)
                super().connect()
                connection.sock.settimeout(original_timeout)
                with client._socket_lock:
                    client._socket = connection.sock
                if client.stop_event is not None and client.stop_event.is_set():
                    client.cancel()
                    client._check_stopped()

        class HTTPConnection(TrackedConnection, http.client.HTTPConnection):
            pass

        class HTTPSConnection(TrackedConnection, http.client.HTTPSConnection):
            pass

        class HTTPHandler(urllib.request.HTTPHandler):
            def http_open(handler, req):
                return handler.do_open(HTTPConnection, req)

        class HTTPSHandler(urllib.request.HTTPSHandler):
            def https_open(handler, req):
                return handler.do_open(HTTPSConnection, req)

        return urllib.request.build_opener(HTTPHandler(), HTTPSHandler()).open(request, timeout=timeout)

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        query: dict | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, dict]:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        self._check_stopped()
        try:
            with self._open(req, timeout) as resp:
                raw = resp.read()
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise HubProtocolError("hub 响应不是合法 UTF-8 JSON") from exc
                if not isinstance(payload, dict):
                    raise HubProtocolError("hub 响应必须是 JSON 对象")
                return int(resp.status), payload
        except urllib.error.HTTPError as e:
            raw = b""
            try:
                raw = e.read()
            except Exception:
                pass
            payload: dict = {}
            if raw:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        payload = parsed
                    else:
                        payload = {"raw": parsed}
                except Exception:
                    payload = {"raw": raw.decode("utf-8", "replace")[:500]}
            try:
                e.close()
            except Exception:
                pass
            raise HubHttpError(int(e.code), payload) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            if is_transient_hub_error(e):
                raise HubConnectionError(f"无法连接 hub {self.base_url}: {e}") from e
            raise HubError(f"hub 请求失败（非瞬态）: {type(e).__name__}: {e}") from e
        finally:
            with self._socket_lock:
                self._socket = None

    def health(self, timeout: float = 5.0) -> dict:
        _, payload = self._request("GET", "/health", timeout=timeout)
        return payload

    def post_message(
        self,
        channel: str,
        client_msg_id: str,
        body: str,
        source_session: str | None = None,
        hop: int = 0,
    ) -> dict:
        payload: dict = {
            "client_msg_id": client_msg_id,
            "body": body,
            "hop": int(hop),
        }
        if source_session is not None:
            payload["source_session"] = source_session
        quoted = urllib.parse.quote(channel, safe="")
        status, data = self._request(
            "POST", f"/channels/{quoted}/messages", body=payload, timeout=20.0
        )
        if status not in (200, 201) or data.get("ok") is not True:
            raise HubProtocolError(f"推送消息回执无效: HTTP {status}")
        message = data.get("message")
        if (not isinstance(message, dict)
                or message.get("client_msg_id") != client_msg_id
                or message.get("channel") != channel
                or message.get("body") != body
                or message.get("author_peer") != self.peer
                or message.get("hop") != hop
                or not isinstance(message.get("seq"), int)
                or isinstance(message.get("seq"), bool) or message["seq"] <= 0):
            raise HubProtocolError("hub 未返回与待发消息身份、正文及频道一致的持久化回执")
        return data

    def get_messages(
        self, channel: str, after_seq: int = 0, wait: float = 0.0, limit: int = ORCA_READ_LIMIT
    ) -> dict:
        wait = max(0.0, min(float(wait), MAX_HUB_LONG_POLL))
        quoted = urllib.parse.quote(channel, safe="")
        status, data = self._request(
            "GET",
            f"/channels/{quoted}/messages",
            query={"after_seq": int(after_seq), "wait": f"{wait:g}", "limit": int(limit)},
            timeout=wait + 15.0,
        )
        if status != 200 or data.get("ok") is not True:
            raise HubProtocolError(f"拉取消息回执无效: HTTP {status}")
        validate_poll_messages(data, channel, after_seq)
        return data

    def status(self, channel: str) -> dict:
        quoted = urllib.parse.quote(channel, safe="")
        status, data = self._request("GET", f"/channels/{quoted}/status", timeout=15.0)
        if status != 200 or not data.get("ok"):
            raise HubProtocolError(f"查询 hub 状态回执无效: HTTP {status}")
        for field in ("last_seq", "message_count"):
            value = data.get(field)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise HubProtocolError(f"hub status 的 {field} 必须是非负整数")
        if not isinstance(data.get("paused"), bool):
            raise HubProtocolError("hub status 的 paused 必须是布尔值")
        return data

    def pause(self, channel: str) -> dict:
        quoted = urllib.parse.quote(channel, safe="")
        status, data = self._request("POST", f"/channels/{quoted}/pause", timeout=15.0)
        if status != 200 or not data.get("ok"):
            raise HubError(f"暂停 hub 频道失败: HTTP {status} {data}")
        return data

    def resume(self, channel: str) -> dict:
        quoted = urllib.parse.quote(channel, safe="")
        status, data = self._request("POST", f"/channels/{quoted}/resume", timeout=15.0)
        if status != 200 or not data.get("ok"):
            raise HubError(f"恢复 hub 频道失败: HTTP {status} {data}")
        return data


def validate_poll_messages(data, channel, after_seq):
    messages = data.get("messages")
    if not isinstance(messages, list):
        raise HubProtocolError("hub 拉取响应缺少 messages 数组")
    latest = data.get("latest_seq")
    if (data.get("channel", channel) != channel
            or not isinstance(data.get("paused", False), bool)
            or (latest is not None and (not isinstance(latest, int) or isinstance(latest, bool) or latest < 0))):
        raise HubProtocolError("hub 拉取响应频道/paused/latest_seq 字段无效")
    previous = int(after_seq)
    for message in messages:
        if not isinstance(message, dict):
            raise HubProtocolError("hub messages 条目不是对象")
        seq = message.get("seq")
        hop = message.get("hop", 0)
        if (not isinstance(seq, int) or isinstance(seq, bool) or seq <= previous
                or message.get("channel", channel) != channel
                or (latest is not None and seq > latest)
                or not isinstance(message.get("body"), str) or not message["body"]
                or not isinstance(message.get("author_peer"), str)
                or not message["author_peer"]
                or not isinstance(hop, int) or isinstance(hop, bool) or hop < 0):
            raise HubProtocolError("hub 消息字段无效或 seq 非严格递增，未推进入站游标")
        previous = seq


# ---------------------------------------------------------------------------
# 同步引擎
# ---------------------------------------------------------------------------


class BridgeContext:
    def __init__(
        self,
        cfg: dict,
        state_store: StateStore,
        orca: OrcaClient,
        poll_interval: float,
        wait_timeout: float,
        total_wait: float,
        verbose: bool = False,
        clock=time.monotonic,
        wait=None,
    ):
        self.clock = clock
        self.wait = wait or (lambda event, seconds: event.wait(seconds))
        self.peer = cfg["peer"]
        self.hub_url = cfg["hub_url"]
        self.token_env = cfg["token_env"]
        self.state_store = state_store
        self.orca = orca
        self.poll_interval = poll_interval
        self.wait_timeout = wait_timeout
        self.total_wait = total_wait
        self.verbose = verbose
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def session_lock(self, session: str) -> threading.Lock:
        key = session_key(session)
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def make_hub(self) -> HubClient:
        token = (os.environ.get(self.token_env) or "").strip()
        if not token:
            raise ConfigError(
                f"环境变量 {self.token_env} 未设置，无法获取 hub token（请先 export {self.token_env}=<你的 token>）"
            )
        return HubClient(self.hub_url, token, self.peer)


class ChannelWorker(threading.Thread):
    """单个绑定 Channel：本机采集线程与网络/入站线程共享原状态和 session 锁。"""

    def __init__(self, channel: str, binding: dict, ctx: BridgeContext):
        super().__init__(name=f"relay-{channel}", daemon=True)
        self.channel = channel
        self.binding = validate_binding(channel, binding)
        self.session = self.binding["session"]
        self.ctx = ctx
        self._stop_event = threading.Event()
        self._log = logging.getLogger(f"orca-relay.channel.{channel}")
        self._latest_local_user = ""
        self._hub_paused = False
        self._last_err_log: dict[str, float] = {}
        self._inject_attempts: dict[int, int] = {}
        self._session_lock = ctx.session_lock(self.session)
        self._retry = RetryBackoff(clock=ctx.clock)
        self.failure = None
        self._runtime_phase = None
        self._last_observation = None
        self._next_diagnostic = ctx.clock()
        self._active_hub = None
        self._collector = None
        self._hub_guard = threading.Lock()
        self._orca = (ctx.orca.with_stop_event(self._stop_event)
                      if isinstance(ctx.orca, OrcaClient) else ctx.orca)

    # ----- 生命周期 -----

    def request_stop(self) -> None:
        self._stop_event.set()
        with self._hub_guard:
            hub = self._active_hub
            if isinstance(hub, HubClient):
                hub.cancel()

    def _should_stop(self) -> bool:
        return self._stop_event.is_set()

    def _sleep(self, seconds: float) -> None:
        if seconds and seconds > 0:
            self.ctx.wait(self._stop_event, seconds)

    def _make_hub(self):
        hub = self.ctx.make_hub()
        if isinstance(hub, HubClient):
            hub.stop_event = self._stop_event
        with self._hub_guard:
            self._active_hub = hub
        return hub

    def _set_runtime(self, phase, **fields):
        if phase == self._runtime_phase and not fields:
            return
        def mut(ch):
            if self.failure is not None and phase != "failed":
                return
            ch["runtime"] = {"phase": phase, "pid": os.getpid(), "updated_at": time.time(), **fields}
        self._update_channel(mut)
        if self.failure is None or phase == "failed":
            self._runtime_phase = phase

    def _diagnostic(self):
        state = self._channel_state()
        summary = pending_outbox_summary(state.get("pending_outbox") or [])
        latest = (self._last_observation or {}).get("last_seq")
        return (f"本机已确认入站游标={state['last_applied_seq']} "
                f"本机待确认发送={summary['count']} 身份范围={summary['first_client_msg_id'] or '-'}"
                f"..{summary['last_client_msg_id'] or '-'} "
                f"channel_latest_seq={latest if latest is not None else 'unknown'} "
                f"回复来源seq范围={summary['source_seq_min'] if summary['source_seq_min'] is not None else '-'}"
                f"..{summary['source_seq_max'] if summary['source_seq_max'] is not None else '-'} "
                + peer_progress_text(self._last_observation, self.ctx.peer))

    def _failed(self, exc):
        self.failure = f"{type(exc).__name__}: {exc}"
        self._log.error("channel 永久失败，停止该通道但不影响其它通道: %s; %s",
                        self.failure, self._diagnostic(), exc_info=self.ctx.verbose)
        self._set_runtime("failed", error=self.failure)

    def _collect_outbound(self):
        try:
            while not self._should_stop():
                self._poll_outbound()
                self._sleep(self.ctx.poll_interval)
        except Exception as exc:
            if not self._should_stop():
                try:
                    self._failed(exc)
                except Exception:
                    self._log.exception("出站采集失败且无法持久化失败状态: %s", self.failure)
                finally:
                    self.request_stop()

    def run(self) -> None:
        self._log.info(
            "worker started: channel=%s session=%s mode=%s prefix=%r max_hops=%s poll_interval=%.2fs",
            self.channel, self.session, self.binding["mode"], self.binding["prefix"],
            self.binding["max_hops"], self.ctx.poll_interval,
        )
        try:
            self._channel_state()
            self._set_runtime("running")
            self._collector = threading.Thread(target=self._collect_outbound,
                                               name=f"relay-outbound-{self.channel}", daemon=True)
            self._collector.start()
            while not self._should_stop():
                started = self.ctx.clock()
                self.sync_once(wait_seconds=self.ctx.poll_interval)
                if self._retry.failures:
                    # 等待切成原有采集节拍；不增加 HTTP 轮询，但断线中继续捕获本机新回复。
                    self._sleep(min(self.ctx.poll_interval, self._retry.remaining()) or 0.01)
                elif self.ctx.clock() - started < 0.005:
                    self._sleep(min(self.ctx.poll_interval, 0.05))
        except Exception as exc:
            if not self._should_stop():
                try:
                    self._failed(exc)
                except Exception:
                    self.failure = f"{type(exc).__name__}: {exc}"
                    self._log.exception("channel 失败且无法持久化失败状态: %s", self.failure)
        finally:
            self.request_stop()
            if self._collector is not None:
                self._collector.join(timeout=3.0)
                if self._collector.is_alive():
                    self.failure = self.failure or "出站采集线程停止超时"
                    self._log.error("%s", self.failure)
            if self.failure is None:
                try:
                    self._set_runtime("stopped")
                except Exception:
                    self._log.exception("无法保存 worker 停止状态")
            self._log.info("worker stopped: channel=%s", self.channel)

    # ----- 日志限流 -----

    def _log_warn_throttled(self, key: str, message: str) -> None:
        now = self.ctx.clock()
        last = self._last_err_log.get(key)
        if last is None or now - last >= ERROR_LOG_THROTTLE_SECONDS:
            self._last_err_log[key] = now
            self._log.warning("%s", message)

    # ----- 状态访问 -----

    def _snapshot_local_agent(self) -> tuple[int, str]:
        try:
            agents = self._orca.list_agents()
            entry = find_agent(agents, self.session)
        except OrcaError as e:
            self._log.debug("初始化快照时 orca agent list 失败: %s", e)
            return 0, ""
        if entry is None:
            return 0, ""
        updated_at = int(entry.get("updatedAt") or 0)
        msg = entry.get("lastAssistantMessage")
        text = msg.strip() if isinstance(msg, str) else ""
        return updated_at, (sha256_text(text) if text else "")

    def _channel_state(self) -> dict:
        data = self.ctx.state_store.read()
        ch = data.get("channels", {}).get(self.channel)
        if ch is not None:
            return normalize_channel_state(ch, self.binding)

        updated_at, assistant_hash = self._snapshot_local_agent()
        applied_seq = 0
        cursor_initialized = False
        init = new_channel_state(
            self.binding,
            updated_at=updated_at,
            assistant_hash=assistant_hash,
            applied_seq=applied_seq,
            cursor_initialized=cursor_initialized,
        )

        def mutator(state: dict):
            channels = state.setdefault("channels", {})
            if self.channel not in channels:
                channels[self.channel] = init
            else:
                normalize_channel_state(channels[self.channel], self.binding)
            return channels[self.channel]

        return normalize_channel_state(self.ctx.state_store.update(mutator), self.binding)

    def _update_channel(self, fn) -> None:
        self.ctx.state_store.mutate_channel(self.channel, fn)

    def _advance_seq(self, seq: int, *, reason=None) -> None:
        def mut(ch: dict) -> None:
            ch["last_applied_seq"] = max(int(ch.get("last_applied_seq") or 0), int(seq))
            if reason:
                ch["last_delivery_error"] = {"seq": seq, "status": "policy_skipped", "outcome": reason,
                                             "meaning": "显式策略消费，不是成功 session 处理"}
            reqs = ch.get("inject_requests")
            if isinstance(reqs, dict):
                for key in list(reqs.keys()):
                    if str(key).isdigit() and int(key) <= int(seq):
                        reqs.pop(key, None)

        self._update_channel(mut)

    def _persist_inject_request(self, seq: int, request_id: str, payload_hash: str) -> None:
        def mut(ch: dict) -> None:
            reqs = ch.setdefault("inject_requests", {})
            if not isinstance(reqs, dict):
                reqs = {}
                ch["inject_requests"] = reqs
            reqs[str(int(seq))] = {
                "request_id": str(request_id),
                "payload_hash": payload_hash,
                "recorded_at": time.time(),
            }
            if len(reqs) > 20:
                keep = sorted(
                    (k for k in reqs.keys() if str(k).isdigit()), key=lambda x: int(x)
                )[-20:]
                ch["inject_requests"] = {k: reqs[k] for k in keep}

        self._update_channel(mut)

    def _send_injection(self, payload: str) -> dict:
        """首次发送不带 --retry-request；仅在 CLI 报结果不确定且给出请求 ID 时只重放。"""
        try:
            return self._orca.send(self.session, payload)
        except OrcaError as e:
            hint_id = extract_replay_request_id(e)
            if not hint_id:
                raise
            self._log.warning(
                "orca agent send 结果不确定（%s），改用 --retry-request %s 只重放原请求，不重新发送",
                e,
                hint_id,
            )
            return self._orca.send(self.session, payload, retry_request=hint_id)

    # ----- 单轮同步 -----

    def sync_once(self, wait_seconds: float) -> None:
        if self._should_stop():
            return
        state = self._channel_state()
        if state.get("paused"):
            self._log.debug("本地已暂停，跳过本轮同步")
            self._sleep(wait_seconds if wait_seconds > 0 else self.ctx.poll_interval)
            return

        # 常驻 worker 独立按原节拍采集；单轮模式在网络前采集，退避不阻塞入队。
        if self._collector is None:
            self._poll_outbound()
        if self._retry.remaining() > 0:
            return
        try:
            if not state.get("cursor_initialized", True):
                hst = self._make_hub().status(self.channel)
                latest = int(hst.get("last_seq") or 0)
                self._last_observation = hst

                def init_mut(ch):
                    ch["last_applied_seq"] = max(int(ch.get("last_applied_seq") or 0), latest)
                    ch["cursor_initialized"] = True

                self._update_channel(init_mut)
                state["last_applied_seq"] = max(int(state.get("last_applied_seq") or 0), latest)
                self._log.info("首次连上 hub，入站游标初始化为 last_seq=%s 以避免回放绑定前历史", latest)

            if not self._hub_paused:
                self._flush_pending()
            if self._should_stop():
                return
            resp = self._make_hub().get_messages(
                self.channel, after_seq=int(state.get("last_applied_seq") or 0),
                wait=wait_seconds, limit=ORCA_READ_LIMIT,
            )
            validate_poll_messages(resp, self.channel, int(state.get("last_applied_seq") or 0))
            if resp.get("closing"):
                raise HubConnectionError("hub 正在关闭，等待重启后重连")
            if resp.get("latest_seq") is not None:
                self._last_observation = dict(self._last_observation or {})
                self._last_observation["last_seq"] = resp["latest_seq"]
            if resp.get("paused"):
                if not self._hub_paused:
                    self._log.info("hub 频道处于暂停状态（paused），暂不投递消息")
                self._hub_paused = True
                self._sleep(wait_seconds if wait_seconds > 0 else self.ctx.poll_interval)
            else:
                if self._hub_paused:
                    self._log.info("hub 频道已恢复（resumed）")
                    self._hub_paused = False
                    self._flush_pending()
                if self._collector is None or resp["messages"]:
                    # 入站前仍作同步来源检查，空长轮询不重复提高本机 CLI 采集频率。
                    self._poll_outbound()
                for msg in resp["messages"]:
                    if self._should_stop():
                        return
                    self._handle_inbound(msg)
                    # 前一条未交付/持久化则停止本批次，不能越过它确认后面的消息。
                    if self._channel_state()["last_applied_seq"] < msg["seq"]:
                        self._sleep(min(self.ctx.poll_interval, 0.5))
                        break

            # 共用原有节拍的诊断查询，非高频心跳；失败不伪称恢复。
            now = self.ctx.clock()
            diagnosed = now >= self._next_diagnostic or bool(self._retry.failures)
            if diagnosed:
                self._last_observation = self._make_hub().status(self.channel)
                self._next_diagnostic = now + DIAGNOSTIC_INTERVAL_SECONDS
            failures = self._retry.reset()
            self._set_runtime("running")
            if failures:
                self._log.info("hub 连接已恢复（此前瞬态失败 %s 次）; %s", failures, self._diagnostic())
            elif diagnosed:
                self._log.info("同步诊断; %s", self._diagnostic())
        except Exception as exc:
            if self._should_stop():
                return
            if not is_transient_hub_error(exc):
                raise
            delay, should_log = self._retry.fail()
            self._set_runtime("retrying", error=f"{type(exc).__name__}: {exc}",
                              retry_in_seconds=delay, failures=self._retry.failures)
            if should_log:
                self._log.warning("hub 瞬态失败，%.1fs 后重试（第 %s 次）: %s; %s",
                                  delay, self._retry.failures, exc, self._diagnostic())

    # ----- 出站检测 -----

    def _poll_outbound(self, session_locked=False) -> None:
        if not session_locked and not self._session_lock.acquire(timeout=0.5):
            self._log.debug("session 锁被占用，跳过本轮出站检查")
            return
        try:
            state = self._channel_state()
            if state.get("paused"):
                return
            try:
                agents = self._orca.list_agents()
            except OrcaError as e:
                self._log_warn_throttled("orca_list", f"orca agent list 失败: {e}")
                return
            entry = find_agent(agents, self.session)
            if entry is None:
                self._log_warn_throttled(
                    "session_missing", f"本机 orca agent list 中未找到 Session {self.session}"
                )
                return

            updated_at = int(entry.get("updatedAt") or 0)
            cursor_updated_at = int(state.get("last_updated_at") or 0)
            if updated_at <= cursor_updated_at:
                return
            if entry.get("state") != "done":
                # Agent 仍在工作/阻塞，等 done 后再处理
                return

            entries: list = []
            read_state = None
            try:
                read = self._orca.read_session(self.session, limit=ORCA_READ_LIMIT)
                entries = read.get("entries") or []
                read_state = read.get("state")
            except OrcaError as e:
                self._log_warn_throttled(
                    "orca_read", f"orca agent read 失败，回退 lastAssistantMessage: {e}"
                )

            # 真实 Orca 在生成中时 orca agent read 会返回 state="working"（可能包含
            # 中间 tool entry 或半截文本）。此时绝不广播，也不推进游标，等轮次稳定结束。
            if isinstance(read_state, str) and read_state.lower() == "working":
                self._log.debug(
                    "orca agent read 显示 Session 仍在 working（updatedAt=%s），暂不中继",
                    updated_at,
                )
                return

            latest_assistant, latest_user, _has_assistant_entry = extract_latest_messages(entries)
            self._latest_local_user = latest_user
            if not latest_assistant.strip():
                fallback = entry.get("lastAssistantMessage")
                latest_assistant = fallback if isinstance(fallback, str) else ""
            assistant_text = latest_assistant.strip()
            raw_hash = sha256_text(assistant_text) if assistant_text else ""

            mode = self.binding["mode"]
            prefix = self.binding["prefix"]
            forward_payload: str | None = None
            skip_reason = ""

            if not assistant_text:
                skip_reason = "回复为空"
            elif is_no_reply(assistant_text):
                skip_reason = "回复为 NO_REPLY"
            elif is_injected_user_text(latest_user):
                # 兜底防回声：该回复由 Bridge 注入对端消息触发，已由入站路径按 hop+1 处理
                skip_reason = "最新 user 消息为 Peer Session 注入（防回声兜底）"
            elif mode == "prefix":
                user_has = (latest_user or "").strip().startswith(prefix)
                asst_has = assistant_text.startswith(prefix)
                if not (user_has or asst_has):
                    skip_reason = f"prefix 模式未匹配 {prefix!r}"
                else:
                    payload = assistant_text
                    if asst_has:
                        payload = assistant_text[len(prefix):].strip()
                    if not payload:
                        skip_reason = "剥离 prefix 后为空"
                    elif is_no_reply(payload):
                        skip_reason = "剥离 prefix 后为 NO_REPLY"
                    else:
                        forward_payload = payload
            else:
                forward_payload = assistant_text

            pending_entry: dict | None = None
            skip_reason_final = skip_reason
            if forward_payload is not None:
                payload_hash = sha256_text(forward_payload)
                sent_hashes = set(state.get("sent_hashes") or [])
                pending_hashes = {
                    p.get("hash")
                    for p in (state.get("pending_outbox") or [])
                    if isinstance(p, dict)
                }
                cursor_hash = state.get("last_assistant_hash") or ""
                if raw_hash and raw_hash == cursor_hash:
                    skip_reason_final = "内容哈希与游标一致（回声/重复）"
                elif payload_hash in sent_hashes or payload_hash in pending_hashes:
                    skip_reason_final = "内容哈希已发送/已在队列"
                else:
                    client_msg_id = outbound_client_msg_id(
                        self.channel, self.session, updated_at, payload_hash
                    )
                    pending_entry = {
                        "client_msg_id": client_msg_id,
                        "body": forward_payload,
                        "hop": 0,
                        "hash": payload_hash,
                        "updated_at": updated_at,
                        "queued_at": time.time(),
                        "origin": "outbound",
                    }

            def mut(ch: dict) -> None:
                ch["last_updated_at"] = max(int(ch.get("last_updated_at") or 0), updated_at)
                ch["last_assistant_hash"] = raw_hash
                if pending_entry is not None:
                    outbox = ch.setdefault("pending_outbox", [])
                    cid = pending_entry["client_msg_id"]
                    if not any(
                        isinstance(p, dict) and p.get("client_msg_id") == cid for p in outbox
                    ):
                        outbox.append(pending_entry)

            self._update_channel(mut)

            if pending_entry is not None:
                self._log.info(
                    "检测到本机新回复（updatedAt=%s），加入待发队列: client_msg_id=%s len=%s",
                    updated_at,
                    pending_entry["client_msg_id"],
                    len(pending_entry["body"]),
                )
            else:
                self._log.info(
                    "本机新回复跳过转发（updatedAt=%s）：%s", updated_at, skip_reason_final
                )
        finally:
            if not session_locked:
                self._session_lock.release()

    # ----- 待发队列 -----

    def _flush_pending(self) -> None:
        state = self._channel_state()
        if state.get("paused"):
            return
        pending = state.get("pending_outbox") or []
        if not pending:
            return
        if not all(isinstance(p, dict) and isinstance(p.get("client_msg_id"), str)
                   and isinstance(p.get("body"), str) for p in pending):
            raise ConfigError("pending_outbox 存在损坏消息，未删除或跳过待发项")
        hub = self._make_hub()

        for entry in pending:
            if self._should_stop():
                return
            try:
                resp = hub.post_message(
                    self.channel,
                    entry["client_msg_id"],
                    entry["body"],
                    source_session=self.session,
                    hop=int(entry.get("hop") or 0),
                )
            except HubHttpError as e:
                if e.status_code == 409 and e.payload.get("error") == "channel_paused":
                    if not self._hub_paused:
                        self._log.info(
                            "hub 频道已暂停（409 channel_paused），待发消息保留，恢复后重试"
                        )
                    self._hub_paused = True
                    return
                raise

            msg = resp.get("message") or {}
            if (not resp.get("ok") or msg.get("client_msg_id") != entry["client_msg_id"]
                    or not isinstance(msg.get("seq"), int) or isinstance(msg.get("seq"), bool)
                    or msg["seq"] <= 0):
                raise HubProtocolError("hub 推送无可信消息身份/seq 回执，保留待发项")
            self._log.info(
                "已推送消息到 hub: channel=%s seq=%s hop=%s origin=%s duplicated=%s",
                self.channel,
                msg.get("seq"),
                entry.get("hop", 0),
                entry.get("origin", "?"),
                resp.get("duplicated"),
            )

            cid = entry["client_msg_id"]
            entry_hash = entry.get("hash")

            def mut(ch: dict, _cid=cid, _hash=entry_hash) -> None:
                ch["pending_outbox"] = [
                    p
                    for p in ch.get("pending_outbox", [])
                    if not (isinstance(p, dict) and p.get("client_msg_id") == _cid)
                ]
                hashes = list(ch.get("sent_hashes") or [])
                if _hash and _hash not in hashes:
                    hashes.append(_hash)
                ch["sent_hashes"] = hashes[-SENT_HASH_LIMIT:]
                ch["last_confirmed_outbound"] = {
                    "client_msg_id": _cid, "seq": msg["seq"], "confirmed_at": time.time(),
                }

            self._update_channel(mut)
            self._hub_paused = False

    # ----- 入站处理 -----

    def _wait_for_request(self, request_id: str) -> tuple[str, dict]:
        deadline = time.monotonic() + self.ctx.total_wait
        while True:
            if self._should_stop():
                return "pending", {"exit_code": 2, "interrupted": True}
            try:
                res = self._orca.wait(request_id, timeout_sec=self.ctx.wait_timeout)
            except OrcaError as e:
                if (e.error_code not in UNCERTAIN_SEND_ERROR_CODES
                        and not isinstance(e.__cause__, subprocess.TimeoutExpired)):
                    raise
                self._log.error("orca agent wait 暂未确认（request=%s）: %s", request_id, e)
                return "pending", {"exit_code": None, "error": str(e)}
            code = res["exit_code"]
            status_name, outcome, _result = parse_wait_payload(res)
            if code == 2 or status_name == "timed_out":
                if time.monotonic() >= deadline:
                    self._log.warning(
                        "等待 request=%s 达到总超时 %.0fs，稍后重试",
                        request_id,
                        self.ctx.total_wait,
                    )
                    return "pending", res
                self._sleep(0.05)
                continue
            if code == 0 and status_name == "done":
                if outcome == "success":
                    return "done", res
                if outcome is not None:
                    self._log.warning(
                        "request=%s 轮次已结束但 outcome=%r（非 success），不回传对端",
                        request_id, outcome,
                    )
                    return "terminal", res
            if code == 1 and status_name in ("unproven", "fenced", "refused"):
                return "terminal", res
            raise OrcaError(
                f"orca agent wait 无可确认终态: exit={code} status={status_name!r} outcome={outcome!r}"
            )

    def _read_latest_assistant(self, entry: dict | None, expected_payload=None) -> tuple[str, int, bool]:
        """读取注入轮次的最终回复，返回 (reply_text, updated_at, stable)。

        真实 Orca 在轮次未稳定时 orca agent read 可能返回 state="working"；
        此时绝不把半截文本当作最终回复，若在有限时间内仍未稳定则返回 stable=False，
        由调用方保留游标稍后重试（复用已持久化的 requestId，只 wait 不重复 send）。
        """
        updated_at = int((entry or {}).get("updatedAt") or 0)
        entries: list = []
        deadline = time.monotonic() + min(max(self.ctx.poll_interval * 10, 0.5), 30.0)
        while True:
            try:
                read = self._orca.read_session(self.session, limit=ORCA_READ_LIMIT)
                entries = read.get("entries") or []
            except OrcaError as e:
                self._log.warning("注入后读取会话失败，不把旧回复当交付: %s", e)
                return "", updated_at, False
            read_state = read.get("state")
            if not isinstance(read_state, str) or read_state.lower() not in ("done", "working", "waiting", "blocked"):
                raise OrcaError(f"注入后会话状态不可交付: {read_state!r}")
            if read_state.lower() != "working":
                break
            if time.monotonic() >= deadline or self._should_stop():
                self._log.warning("注入后 orca agent read 仍为 working，暂不读取半截回复")
                return "", updated_at, False
            self._sleep(0.2)
        latest_assistant, latest_user, _has = extract_latest_messages(entries)
        if (expected_payload is not None and latest_user
                and not is_injected_user_text(latest_user)
                and latest_user != self._latest_local_user):
            # 入站 wait 与 read 之间发生了新本机轮次。先捕获它，再只取对应注入
            # user 后、下一条 user 前的 assistant，不能把人类回复误标为 hop+1。
            self._poll_outbound(session_locked=True)
            positions = [i for i, item in enumerate(entries) if isinstance(item, dict)
                         and item.get("kind") == "message" and item.get("role") == "user"
                         and item.get("text") == expected_payload]
            if not positions:
                self._log.warning("注入后出现并发本机轮次，但 read 窗口无法定位该注入回复；保留游标")
                return "", updated_at, False
            latest_assistant = ""
            for item in entries[positions[-1] + 1:]:
                if not isinstance(item, dict) or item.get("kind") != "message":
                    continue
                if item.get("role") == "user":
                    break
                if item.get("role") == "assistant" and isinstance(item.get("text"), str):
                    latest_assistant = item["text"]
            if not latest_assistant:
                self._log.warning("并发本机轮次覆盖了注入，但 read 窗口没有注入的最终回复；保留游标")
                return "", updated_at, False
            return latest_assistant.strip(), updated_at, True
        if not latest_assistant.strip() and entry is not None:
            fallback = entry.get("lastAssistantMessage")
            if isinstance(fallback, str):
                latest_assistant = fallback
        return latest_assistant.strip(), updated_at, True

    def _handle_inbound(self, msg: dict) -> None:
        seq = int(msg.get("seq") or 0)
        author = msg.get("author_peer") or ""
        body = msg.get("body") or ""
        hop = int(msg.get("hop") or 0)

        state = self._channel_state()
        if seq <= int(state.get("last_applied_seq") or 0):
            return

        if author == self.ctx.peer:
            self._advance_seq(seq)
            self._log.debug("跳过自己发出的消息 seq=%s", seq)
            return

        max_hops = int(self.binding.get("max_hops") or 0)
        if max_hops > 0 and hop >= max_hops:
            self._log.info(
                "达到 max_hops=%s 安全阀（seq=%s hop=%s），跳过注入并推进游标",
                max_hops,
                seq,
                hop,
            )
            self._advance_seq(seq, reason="max_hops")
            return

        pending_reply: dict | None = None
        reply_pushed = False

        with self._session_lock:
            if self._should_stop():
                return
            state = self._channel_state()
            if state.get("paused"):
                self._log.info("本地暂停期间收到 seq=%s，保留未消费，待恢复后处理", seq)
                return
            if seq <= int(state.get("last_applied_seq") or 0):
                return

            payload = build_injection_payload(author, self.channel, body)
            payload_hash = sha256_text(payload)
            recorded = (state.get("inject_requests") or {}).get(str(seq))
            request_id: str | None = None
            if isinstance(recorded, dict):
                recorded_hash = recorded.get("payload_hash")
                if recorded_hash != payload_hash:
                    # 升级前已 send 的 payload 曾剥离正文首尾空白；只复用旧回执，
                    # 不再次 send、更不改 hub 消息正文。其它不一致按损坏状态失败。
                    legacy_payload = build_injection_payload(author, self.channel, body.strip())
                    if recorded_hash != sha256_text(legacy_payload):
                        raise ConfigError(f"seq={seq} 的已发送回执 payload_hash 不匹配，拒绝重复 send")
                    payload = legacy_payload
                    self._log.info("复用旧版空白归一化注入回执 seq=%s（不重发原消息）", seq)
                request_id = recorded["request_id"].strip()
                self._log.info(
                    "复用已发送的注入请求: seq=%s requestId=%s（不重复 send，直接 wait）",
                    seq,
                    request_id,
                )
            if request_id is None:
                self._log.info(
                    "注入对端消息: seq=%s from=%s hop=%s -> %s",
                    seq,
                    author,
                    hop,
                    self.session,
                )
                try:
                    sent = self._send_injection(payload)
                    request_id = sent["request_id"]
                except OrcaError as e:
                    attempts = self._inject_attempts.get(seq, 0) + 1
                    self._inject_attempts[seq] = attempts
                    self._log.error("注入失败 seq=%s（第 %s 次）: %s", seq, attempts, e)
                    if attempts >= MAX_INJECT_ATTEMPTS:
                        raise OrcaError(
                            f"注入连续失败 {MAX_INJECT_ATTEMPTS} 次，保留 seq={seq} 未确认游标: {e}"
                        ) from e
                    return
                # 真实 CLI 没有客户端预置幂等键；在 wait 前持久化回执 requestId，
                # 后续重试（包括进程重启）只 wait 同一 requestId，不再重复 send。
                self._persist_inject_request(seq, request_id, payload_hash)
                self._log.info(
                    "注入请求已发送: seq=%s requestId=%s replayed=%s",
                    seq,
                    request_id,
                    sent.get("replayed"),
                )
                # 外部人类可在两次 CLI 之间插入回复；如果 send 排队且最新 user
                # 已换成普通本机消息，先采集该回复，再等入站轮次，不能标成 hop+1。
                receipt = (sent.get("raw") or {}).get("result", {}).get("receipt", {})
                if receipt.get("delivery") == "admitted_queued":
                    try:
                        after_send = self._orca.read_session(self.session, limit=ORCA_READ_LIMIT)
                        latest_user = extract_latest_messages(after_send.get("entries") or [])[1]
                        if latest_user and not is_injected_user_text(latest_user):
                            self._poll_outbound(session_locked=True)
                    except OrcaError:
                        pass

            status, wait_info = self._wait_for_request(request_id)
            if status == "pending":
                self._log.warning(
                    "等待 request=%s（seq=%s）尚未完成，保留游标稍后重试",
                    request_id,
                    seq,
                )
                return

            entry = None
            try:
                entry = find_agent(self._orca.list_agents(), self.session)
            except OrcaError as e:
                self._log_warning_once(f"注入后 orca agent list 失败: {e}")

            if status == "done":
                reply_text, updated_at, stable = self._read_latest_assistant(entry, expected_payload=payload)
                if not stable:
                    self._log.warning(
                        "注入完成但最终回复尚不可确认（seq=%s），保留游标稍后重试",
                        seq,
                    )
                    return
                raw_hash = sha256_text(reply_text) if reply_text else ""
                if reply_text and not is_no_reply(reply_text):
                    body_hash = sha256_text(reply_text)
                    cid = inbound_reply_client_msg_id(self.channel, seq, self.ctx.peer)
                    pending_reply = {
                        "client_msg_id": cid,
                        "body": reply_text,
                        "hop": hop + 1,
                        "hash": body_hash,
                        "source_seq": seq,
                        "queued_at": time.time(),
                        "origin": "reply",
                    }
                else:
                    self._log.info(
                        "对端 Session 回复为空或 NO_REPLY（seq=%s），本轮互通自然收敛",
                        seq,
                    )

                def mut(ch: dict) -> None:
                    ch["last_applied_seq"] = max(int(ch.get("last_applied_seq") or 0), seq)
                    ch["last_updated_at"] = max(
                        int(ch.get("last_updated_at") or 0), updated_at
                    )
                    ch["last_assistant_hash"] = raw_hash
                    reqs = ch.get("inject_requests")
                    if isinstance(reqs, dict):
                        reqs.pop(str(seq), None)
                    if pending_reply is not None:
                        outbox = ch.setdefault("pending_outbox", [])
                        cid2 = pending_reply["client_msg_id"]
                        if not any(
                            isinstance(p, dict) and p.get("client_msg_id") == cid2
                            for p in outbox
                        ):
                            outbox.append(pending_reply)

                # 必须在释放串行锁前更新本地游标，防止出站轮询把注入触发的回复当人类消息重复发送
                self._update_channel(mut)
                self._inject_attempts.pop(seq, None)
                reply_pushed = pending_reply is not None
                self._log.info(
                    "注入完成: seq=%s reply_len=%s -> %s",
                    seq,
                    len(reply_text),
                    f"待回传 hop={hop + 1}" if reply_pushed else "不回传（空/NO_REPLY）",
                )
            else:
                # exit 1 / status != done 的终止态（unproven/fenced/refused 等）：记录并推进游标
                wait_status, wait_outcome, _wait_result = parse_wait_payload(wait_info or {})
                self._log.error(
                    "等待 request=%s 进入非成功终止态（exit=%s status=%s outcome=%s），跳过回传并推进游标",
                    request_id,
                    (wait_info or {}).get("exit_code"),
                    wait_status,
                    wait_outcome,
                )
                updated_at = int((entry or {}).get("updatedAt") or 0)

                def mut_term(ch: dict) -> None:
                    ch["last_applied_seq"] = max(int(ch.get("last_applied_seq") or 0), seq)
                    if updated_at:
                        ch["last_updated_at"] = max(
                            int(ch.get("last_updated_at") or 0), updated_at
                        )
                    ch["last_delivery_error"] = {
                        "seq": seq, "status": wait_status, "outcome": wait_outcome,
                        "meaning": "Orca 已接收但轮次非成功终止，按契约消费；不是成功处理确认",
                    }
                    reqs = ch.get("inject_requests")
                    if isinstance(reqs, dict):
                        reqs.pop(str(seq), None)

                self._update_channel(mut_term)
                self._inject_attempts.pop(seq, None)

        if reply_pushed and not self._should_stop():
            if not self._hub_paused:
                self._flush_pending()

    def _log_warning_once(self, message: str) -> None:
        self._log.warning("%s", message)


# ---------------------------------------------------------------------------
# CLI 处理函数
# ---------------------------------------------------------------------------


def _resolve_paths(args: argparse.Namespace) -> tuple[str, str]:
    config_path = resolve_config_path(getattr(args, "config", None))
    state_path = resolve_state_path(config_path, getattr(args, "state", None))
    return config_path, state_path


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def _state_channel_or_default(store: StateStore, channel: str, binding: dict) -> dict:
    def mutator(state: dict):
        channels = state.setdefault("channels", {})
        ch = channels.get(channel)
        if ch is None:
            ch = new_channel_state(binding, 0, "", 0, False)
            channels[channel] = ch
        return normalize_channel_state(ch, binding)

    return store.update(mutator)


def cmd_init(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    hub_url = (args.hub_url or "").strip().rstrip("/")
    if not hub_url.startswith(("http://", "https://")):
        raise ConfigError("--hub-url 必须以 http:// 或 https:// 开头")
    peer = (args.peer or "").strip()
    if not PEER_NAME_RE.match(peer):
        raise ConfigError(
            f"非法 --peer {peer!r}：只允许字母、数字、下划线、点和连字符，长度 1~64"
        )
    token_env = (args.token_env or "").strip()
    if not ENV_NAME_RE.match(token_env):
        raise ConfigError(f"非法 --token-env 环境变量名 {token_env!r}")

    existing = None
    if os.path.exists(config_path):
        if not args.force:
            raise ConfigError(
                f"配置文件已存在: {config_path}；如需更新连接信息请加 --force（已有通道绑定会保留）"
            )
        try:
            existing = load_config(config_path, required=False)
        except ConfigError:
            existing = None

    cfg = existing if existing is not None else {"channels": {}}
    cfg["hub_url"] = hub_url
    cfg["peer"] = peer
    cfg["token_env"] = token_env
    save_config(config_path, cfg)

    store = StateStore(state_path)
    store.ensure_exists()

    info = {
        "config": config_path,
        "state": state_path,
        "hub_url": hub_url,
        "peer": peer,
        "token_env": token_env,
        "channels": sorted(cfg.get("channels", {}).keys()),
    }
    if getattr(args, "as_json", False):
        _print_json(info)
    else:
        print(f"已初始化配置: {config_path}（权限 0600，不保存明文 token）")
        print(f"状态文件: {state_path}")
        print(f"hub_url={hub_url} peer={peer} token_env={token_env}")
        print(
            f"下一步: export {token_env}='<hub 分配给你的 token>' 后运行 "
            f"bind <channel> orca_session_id:<uuid>"
        )
    return 0


def cmd_bind(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    cfg = load_config(config_path)
    channel = validate_channel(args.channel)
    session = normalize_session_id(args.session)
    mode = args.mode
    if mode not in ("auto", "prefix"):
        raise ConfigError("--mode 必须是 auto 或 prefix")
    prefix = args.prefix if args.prefix is not None else DEFAULT_PREFIX
    if not isinstance(prefix, str) or not prefix:
        raise ConfigError("--prefix 必须是非空字符串")
    max_hops = args.max_hops
    if max_hops < 0:
        raise ConfigError("--max-hops 必须是非负整数（0 表示不限跳数）")
    binding = validate_binding(
        channel,
        {"session": session, "mode": mode, "prefix": prefix, "max_hops": max_hops},
    )

    orca = OrcaClient()
    try:
        agents = orca.list_agents()
    except OrcaError as e:
        raise RelayError(f"无法校验本地 Session：{e}") from e
    entry = find_agent(agents, session)
    listed_in_agent_list = entry is not None
    if entry is None:
        # 真实 Orca 新建的 chat 在首轮对话前不会出现在 orca agent list 中，
        # 但 orca agent read 已能返回其 kind/orcaSessionId/entries；用 read 兜底校验。
        try:
            read = orca.read_session(session, limit=ORCA_READ_LIMIT)
        except OrcaError as e:
            available = []
            for a in agents:
                if isinstance(a, dict) and a.get("kind") == "chat":
                    available.append(str(a.get("orcaSessionId") or "?"))
            hint = f"；本机可用 chat Session: {', '.join(available)}" if available else ""
            raise RelayError(
                f"Session {session} 未在本机 orca agent list 中找到{hint}（orca agent read: {e}）"
            ) from e
        entry = {
            "orcaSessionId": read.get("orca_session_id") or session,
            "kind": read.get("kind"),
            "state": read.get("state"),
            "updatedAt": 0,
            "lastAssistantMessage": "",
        }
        _latest_assistant, _latest_user, _has = extract_latest_messages(
            read.get("entries") or []
        )
        entry["lastAssistantMessage"] = _latest_assistant
    kind = entry.get("kind")
    if kind != "chat":
        raise RelayError(
            f"拒绝绑定 {session}：其 kind={kind!r}，只有 kind=='chat' 的 Session "
            f"允许被 relay 绑定与注入"
        )
    entry_state = entry.get("state")
    if isinstance(entry_state, str) and entry_state.lower() == "working":
        raise RelayError(
            f"拒绝绑定 {session}：该 Session 当前仍在 working 生成中，"
            f"绑定前请等待本轮结束并进入空闲态（done/blocked/waiting）"
        )

    updated_at = int(entry.get("updatedAt") or 0)
    last_msg = entry.get("lastAssistantMessage")
    last_text = last_msg.strip() if isinstance(last_msg, str) else ""
    assistant_hash = sha256_text(last_text) if last_text else ""

    applied_seq = 0
    cursor_initialized = False
    hub_paused = False
    hub_note = ""
    try:
        hub = HubClient.from_config(cfg)
        hst = hub.status(channel)
        applied_seq = int(hst.get("last_seq") or 0)
        cursor_initialized = True
        hub_paused = bool(hst.get("paused"))
        hub_note = f"入站游标从 hub 当前 last_seq={applied_seq} 开始"
    except (ConfigError, HubError) as e:
        hub_note = f"暂未获取 hub 游标（{e}）；首次连上 hub 时会从当时最新 seq 开始，避免回放历史"

    cfg["channels"][channel] = binding
    save_config(config_path, cfg)

    store = StateStore(state_path)
    ch_state = new_channel_state(
        binding,
        updated_at=updated_at,
        assistant_hash=assistant_hash,
        applied_seq=applied_seq,
        cursor_initialized=cursor_initialized,
    )
    store.set_channel(channel, ch_state)

    info = {
        "channel": channel,
        "binding": binding,
        "snapshot": {
            "last_updated_at": updated_at,
            "last_assistant_hash": assistant_hash,
            "last_applied_seq": applied_seq,
            "cursor_initialized": cursor_initialized,
            "listed_in_agent_list": listed_in_agent_list,
        },
        "hub_note": hub_note,
        "hub_paused": hub_paused,
    }
    if getattr(args, "as_json", False):
        _print_json(info)
    else:
        print(f"已绑定通道 {channel} -> {session}")
        print(
            f"mode={binding['mode']} prefix={binding['prefix']!r} max_hops={binding['max_hops']}"
        )
        print(
            f"已快照本机游标: updatedAt={updated_at} assistant_hash={assistant_hash[:12] or '-'} "
            f"（绑定前的历史回复不会广播）"
        )
        print(hub_note)
        if hub_paused:
            print("注意: hub 上该频道当前处于 paused 状态，请运行 resume 后再启动 up。")
    return 0


def cmd_unbind(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    cfg = load_config(config_path)
    channel = validate_channel(args.channel)
    if channel not in cfg["channels"]:
        raise RelayError(f"通道 {channel} 未绑定")
    del cfg["channels"][channel]
    save_config(config_path, cfg)

    store = StateStore(state_path)

    def mutator(state: dict):
        return state.setdefault("channels", {}).pop(channel, None)

    store.update(mutator)
    if getattr(args, "as_json", False):
        _print_json({"channel": channel, "unbound": True})
    else:
        print(f"已解绑通道 {channel}（配置与本地状态已移除）")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    cfg = load_config(config_path)
    store = StateStore(state_path)
    state = store.read()
    rows = []
    for channel in sorted(cfg["channels"].keys()):
        binding = cfg["channels"][channel]
        ch_state = normalize_channel_state(
            dict(state.get("channels", {}).get(channel) or {}), binding
        )
        rows.append(
            {
                "channel": channel,
                "session": binding["session"],
                "mode": binding["mode"],
                "prefix": binding["prefix"],
                "max_hops": binding["max_hops"],
                "local_paused": bool(ch_state["paused"]),
                "last_applied_seq": int(ch_state["last_applied_seq"]),
                "last_updated_at": int(ch_state["last_updated_at"]),
                "pending_outbox": len(ch_state["pending_outbox"]),
            }
        )
    if getattr(args, "as_json", False):
        _print_json({"config": config_path, "state": state_path, "channels": rows})
        return 0
    if not rows:
        print(f"（暂无绑定通道，配置文件: {config_path}）")
        return 0
    print(f"配置文件: {config_path}")
    print("channel | session | mode | prefix | max_hops | paused | last_seq | pending")
    for r in rows:
        print(
            f"{r['channel']} | {r['session']} | {r['mode']} | {r['prefix']!r} | "
            f"{r['max_hops']} | {r['local_paused']} | {r['last_applied_seq']} | "
            f"{r['pending_outbox']}"
        )
    return 0


def pending_outbox_summary(pending):
    entries = [p for p in pending if isinstance(p, dict)]
    source_seqs = [p["source_seq"] for p in entries if isinstance(p.get("source_seq"), int)]
    return {
        "count": len(pending), "meaning": "本机待确认发送；可能已被 hub 写入但响应尚未收到",
        "first_client_msg_id": entries[0].get("client_msg_id") if entries else None,
        "last_client_msg_id": entries[-1].get("client_msg_id") if entries else None,
        "source_seq_min": min(source_seqs) if source_seqs else None,
        "source_seq_max": max(source_seqs) if source_seqs else None,
        "known_identities": [
            {"client_msg_id": p.get("client_msg_id"), "source_seq": p.get("source_seq"),
             "origin": p.get("origin")}
            for p in entries
        ],
    }


def delivery_progress(observation):
    """并列两方向证据，不以 online、全局 seq 或消息时间推断收到/处理。"""
    if not isinstance(observation, dict) or not isinstance(observation.get("peers"), list):
        return []
    peers = [p for p in observation["peers"] if isinstance(p, dict)]
    rows = []
    for sender in peers:
        for receiver in peers:
            if sender.get("peer") == receiver.get("peer"):
                continue
            sent = sender.get("last_authored_seq", sender.get("last_post_seq"))
            cursor = receiver.get("reported_after_seq")
            known = (isinstance(sent, int) and isinstance(cursor, int)
                     and not receiver.get("cursor_ahead_of_channel"))
            rows.append({
                "from_peer": sender.get("peer"), "to_peer": receiver.get("peer"),
                "hub_last_post_seq": sent, "peer_reported_after_seq": cursor,
                "unreported_message_count": (
                    receiver["unreported_by_author"].get(sender.get("peer"), 0)
                    if isinstance(receiver.get("unreported_by_author"), dict) else None
                ),
                "peer_reported_at": receiver.get("reported_after_seq_at"),
                "hub_last_returned_seq": receiver.get("last_returned_seq"),
                "hub_last_returned_at": receiver.get("last_returned_at"),
                "awaiting_cursor_report": sent > cursor if known else None,
                "seq_span": max(0, sent - cursor) if known else None,
                "meaning": "仅为 hub 写入与对端报告游标的比较，不是漏收条数或 session 交付确认",
            })
    return rows


def peer_progress_text(hub_status, local_peer):
    observation = (hub_status or {}).get("peer_observation")
    if not isinstance(observation, dict):
        return "对端在线/拉取进度=unknown（旧 hub 或尚无观测）"
    texts = []
    for row in delivery_progress(observation):
        if local_peer not in (row["from_peer"], row["to_peer"]):
            continue
        sent = row["hub_last_post_seq"]
        cursor = row["peer_reported_after_seq"]
        texts.append(
            f"{row['from_peer']}→{row['to_peer']}: hub写入={sent if sent is not None else 'unknown'} "
            f"对端报告游标={cursor if cursor is not None else 'unknown'} "
            f"报告时间={row['peer_reported_at'] or 'unknown'} "
            f"hub已返回={row['hub_last_returned_seq'] if row['hub_last_returned_seq'] is not None else 'unknown'} "
            f"序号跨度={row['seq_span'] if row['seq_span'] is not None else 'unknown'} "
            f"未获游标覆盖条数={row['unreported_message_count'] if row['unreported_message_count'] is not None else 'unknown'} "
            f"待游标确认={row['awaiting_cursor_report'] if row['awaiting_cursor_report'] is not None else 'unknown'}"
        )
    return (("; ".join(texts) + f"; 观测时间={observation.get('observed_at') or 'unknown'}"
             "（缓存观测；序号跨度非漏收条数，非 session 处理确认）")
            if texts else "对端拉取进度=unknown（尚无对端观测）")


def _collect_status(cfg: dict, store: StateStore, channel: str) -> dict:
    binding = cfg["channels"][channel]
    ch_state_raw = store.read().get("channels", {}).get(channel)
    ch_state = normalize_channel_state(dict(ch_state_raw or {}), binding)
    info = {
        "channel": channel,
        "session": binding["session"],
        "mode": binding["mode"],
        "prefix": binding["prefix"],
        "max_hops": binding["max_hops"],
        "local_paused": bool(ch_state["paused"]),
        "last_updated_at": int(ch_state["last_updated_at"]),
        "last_assistant_hash": ch_state["last_assistant_hash"],
        "last_applied_seq": int(ch_state["last_applied_seq"]),
        "cursor_initialized": bool(ch_state["cursor_initialized"]),
        "pending_outbox": len(ch_state["pending_outbox"]),
        "pending_confirmation": pending_outbox_summary(ch_state["pending_outbox"]),
        "runtime": ch_state_raw.get("runtime") if isinstance(ch_state_raw, dict) else None,
        "last_delivery_error": ch_state_raw.get("last_delivery_error") if isinstance(ch_state_raw, dict) else None,
        "last_confirmed_outbound": ch_state_raw.get("last_confirmed_outbound") if isinstance(ch_state_raw, dict) else None,
        "sent_hashes": len(ch_state["sent_hashes"]),
        "hub": None,
        "hub_error": None,
    }
    try:
        hub = HubClient.from_config(cfg)
        hst = hub.status(channel)
        info["hub"] = {
            "paused": bool(hst.get("paused")),
            "message_count": int(hst.get("message_count") or 0),
            "last_seq": int(hst.get("last_seq") or 0),
            "updated_at": hst.get("updated_at"),
            "peer_observation": hst.get("peer_observation"),
            "directions": delivery_progress(hst.get("peer_observation")),
        }
    except (ConfigError, HubError) as e:
        info["hub_error"] = str(e)
    return info


def _print_progress(info):
    pending = info["pending_confirmation"]
    print(f"  本机待确认发送: {pending['count']} 条（可能已写入 hub，不能据此称服务未收到）")
    if pending["count"]:
        print(f"    client_msg_id 范围: {pending['first_client_msg_id']} .. {pending['last_client_msg_id']}")
        if pending["source_seq_min"] is not None:
            print(f"    回复来源 seq: {pending['source_seq_min']} .. {pending['source_seq_max']}")
    confirmed = info.get("last_confirmed_outbound")
    if isinstance(confirmed, dict):
        print(f"  本机最近确认写入 hub: seq={confirmed.get('seq')} client_msg_id={confirmed.get('client_msg_id')} "
              "（不是对端处理确认）")
    runtime = info.get("runtime")
    if isinstance(runtime, dict):
        print(f"  最近 worker 状态: {runtime.get('phase')} pid={runtime.get('pid')} at={runtime.get('updated_at')}")
        if runtime.get("error"):
            print(f"    原因: {runtime['error']}")
    delivery_error = info.get("last_delivery_error")
    if isinstance(delivery_error, dict):
        print(f"  最近非成功消费: seq={delivery_error.get('seq')} status={delivery_error.get('status')} "
              f"outcome={delivery_error.get('outcome')}（不是成功处理）")
    observation = (info.get("hub") or {}).get("peer_observation")
    if not isinstance(observation, dict):
        print("  对端在线/拉取进度: unknown（旧 hub 或 hub 不可用，不等于 offline）")
        return
    print(f"  在线观测: 内存、起始 {observation.get('started_at')}，重启即重置；不是 session 处理确认")
    for peer in observation.get("peers", []):
        cursor = peer.get("reported_after_seq")
        returned = peer.get("last_returned_seq")
        gap = peer.get("seq_gap")
        print(f"    {peer['peer']}: {peer.get('state', 'unknown')} last_seen={peer.get('last_seen_at') or 'unknown'} "
              f"last_poll={peer.get('last_poll_at') or 'unknown'} active_polls={peer.get('active_polls', 0)} "
              f"离线时长={peer.get('offline_for_seconds') if peer.get('offline_for_seconds') is not None else 'unknown'}s")
        print(f"      报告 after_seq={cursor if cursor is not None else 'unknown'} at={peer.get('reported_after_seq_at') or 'unknown'} "
              f"hub 已返回 seq={returned if returned is not None else 'unknown'} "
              f"latest 序号跨度={gap if gap is not None else 'unknown'}（不是漏收条数） "
              f"cursor_regressed={peer.get('cursor_regressed', False)}")
    print("  双向进度（可与本机待发并存，交叉收发不等于重复/回声）:")
    for row in info["hub"].get("directions", []):
        waiting = row["awaiting_cursor_report"]
        label = "unknown" if waiting is None else ("等待对端游标报告" if waiting else "对端已报告覆盖该写入序号")
        print(f"    {row['from_peer']} → {row['to_peer']}: {label}; hub写入seq={row['hub_last_post_seq']} "
              f"对端after_seq={row['peer_reported_after_seq']} 观察={row['peer_reported_at'] or 'unknown'} "
              f"未获报告覆盖条数={row['unreported_message_count'] if row['unreported_message_count'] is not None else 'unknown'}")


def cmd_status(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    cfg = load_config(config_path)
    store = StateStore(state_path)
    if args.channel:
        channel = validate_channel(args.channel)
        if channel not in cfg["channels"]:
            raise RelayError(f"通道 {channel} 未绑定")
        info = _collect_status(cfg, store, channel)
        if getattr(args, "as_json", False):
            _print_json(info)
        else:
            print(f"通道: {info['channel']}")
            print(f"  session: {info['session']}")
            print(
                f"  mode={info['mode']} prefix={info['prefix']!r} max_hops={info['max_hops']}"
            )
            print(f"  本地暂停: {info['local_paused']}")
            print(
                f"  last_updated_at={info['last_updated_at']} "
                f"last_assistant_hash={info['last_assistant_hash'][:12] or '-'}"
            )
            print(
                f"  last_applied_seq={info['last_applied_seq']} "
                f"cursor_initialized={info['cursor_initialized']}"
            )
            print(
                f"  待发队列: {info['pending_outbox']} 条，已发送哈希记录: {info['sent_hashes']} 条"
            )
            if info["hub"]:
                print(
                    f"  hub: paused={info['hub']['paused']} "
                    f"message_count={info['hub']['message_count']} "
                    f"last_seq={info['hub']['last_seq']}"
                )
            else:
                print(f"  hub: 不可用（{info['hub_error']}）")
            _print_progress(info)
        return 0

    infos = [_collect_status(cfg, store, ch) for ch in sorted(cfg["channels"].keys())]
    if getattr(args, "as_json", False):
        _print_json({"config": config_path, "state": state_path, "channels": infos})
        return 0
    if not infos:
        print(f"（暂无绑定通道，配置文件: {config_path}）")
        return 0
    for info in infos:
        line = (
            f"{info['channel']}: session={info['session']} mode={info['mode']} "
            f"local_paused={info['local_paused']} last_applied_seq={info['last_applied_seq']} "
            f"pending={info['pending_outbox']}"
        )
        if info["hub"]:
            line += f" hub_paused={info['hub']['paused']} hub_last_seq={info['hub']['last_seq']}"
        else:
            line += f" hub_error={info['hub_error']}"
        print(line)
        _print_progress(info)
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    cfg = load_config(config_path)
    channel = validate_channel(args.channel)
    if channel not in cfg["channels"]:
        raise RelayError(f"通道 {channel} 未绑定")
    binding = cfg["channels"][channel]
    store = StateStore(state_path)

    # 先落本地暂停，确保立即停止本机注入与出站
    def mut(state: dict):
        ch = state.setdefault("channels", {}).get(channel)
        if ch is None:
            ch = new_channel_state(binding, 0, "", 0, False)
            state["channels"][channel] = ch
        normalize_channel_state(ch, binding)
        ch["paused"] = True
        return ch

    store.update(mut)

    try:
        hub = HubClient.from_config(cfg)
        hst = hub.pause(channel)
    except (ConfigError, HubError) as e:
        raise RelayError(f"已设置本地暂停，但通知 hub 暂停失败：{e}") from e

    info = {"channel": channel, "local_paused": True, "hub_paused": bool(hst.get("paused"))}
    if getattr(args, "as_json", False):
        _print_json(info)
    else:
        print(f"已暂停通道 {channel}（本地 + hub）。急停生效；恢复请运行 resume {channel}")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    cfg = load_config(config_path)
    channel = validate_channel(args.channel)
    if channel not in cfg["channels"]:
        raise RelayError(f"通道 {channel} 未绑定")
    binding = cfg["channels"][channel]
    store = StateStore(state_path)
    _state_channel_or_default(store, channel, binding)

    try:
        hub = HubClient.from_config(cfg)
        hst = hub.resume(channel)
    except (ConfigError, HubError) as e:
        raise RelayError(f"通知 hub 恢复失败，本地仍保持暂停：{e}") from e

    def mut(state: dict):
        ch = state.setdefault("channels", {}).get(channel)
        if ch is None:
            ch = new_channel_state(binding, 0, "", 0, False)
            state["channels"][channel] = ch
        normalize_channel_state(ch, binding)
        ch["paused"] = False
        return ch

    store.update(mut)
    info = {"channel": channel, "local_paused": False, "hub_paused": bool(hst.get("paused"))}
    if getattr(args, "as_json", False):
        _print_json(info)
    else:
        print(f"已恢复通道 {channel}（本地 + hub）")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    config_path, state_path = _resolve_paths(args)
    cfg = load_config(config_path)
    poll_interval = float(args.poll_interval)
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ConfigError("--poll-interval 必须是有限正数")
    wait_timeout = float(args.wait_timeout)
    total_wait = float(args.total_wait)
    if not all(math.isfinite(v) and v > 0 for v in (wait_timeout, total_wait)):
        raise ConfigError("--wait-timeout 与 --total-wait 必须是有限正数")

    # 提前校验 token 环境变量
    token_env = cfg["token_env"]
    if not (os.environ.get(token_env) or "").strip():
        raise ConfigError(
            f"环境变量 {token_env} 未设置，无法获取 hub token（请先 export {token_env}=<你的 token>）"
        )

    store = StateStore(state_path)
    store.ensure_exists()
    orca = OrcaClient()

    def make_context(current_cfg: dict) -> BridgeContext:
        return BridgeContext(
            current_cfg,
            state_store=store,
            orca=orca,
            poll_interval=poll_interval,
            wait_timeout=wait_timeout,
            total_wait=total_wait,
            verbose=bool(getattr(args, "verbose", False)),
        )

    if args.once:
        ctx = make_context(cfg)
        if not cfg["channels"]:
            logger.info("当前没有绑定通道，--once 无事可做")
            return 0
        failed = False
        for channel, binding in cfg["channels"].items():
            worker = ChannelWorker(channel, binding, ctx)
            try:
                worker.sync_once(wait_seconds=0.0)
                if worker._retry.failures:
                    failed = True
            except Exception as e:  # noqa: BLE001
                failed = True
                logger.error("通道 %s 单轮同步失败: %s", channel, e)
        return 1 if failed else 0

    stop_event = threading.Event()
    previous_signals = install_stop_signals(stop_event)
    pid_file = getattr(args, "pid_file", None) or state_path + ".up.pid"
    lease = ProcessLease(pid_file, stop_event, kind="relay", log=logger)
    try:
        lease.__enter__()
    except (OSError, ValueError, RuntimeError) as exc:
        restore_signals(previous_signals)
        raise ConfigError(str(exc)) from exc

    logger.info(
        "relay up starting: config=%s state=%s peer=%s hub=%s poll_interval=%.2fs",
        config_path,
        state_path,
        cfg["peer"],
        cfg["hub_url"],
        poll_interval,
    )

    workers: dict[str, tuple[str, ChannelWorker]] = {}
    config_sig: str | None = None
    exit_code = 0

    def worker_signature(current_cfg, name):
        return json.dumps({"binding": current_cfg["channels"][name],
                           "hub_url": current_cfg["hub_url"], "peer": current_cfg["peer"],
                           "token_env": current_cfg["token_env"]},
                          sort_keys=True, ensure_ascii=False)

    def stop_worker(name: str) -> None:
        sig, worker = workers[name]
        worker.request_stop()
        worker.join(timeout=7.0)
        if worker.is_alive() or (worker._collector is not None and worker._collector.is_alive()):
            raise RelayError(f"worker {name} 停止超时；拒绝启动重叠的同 session worker")
        workers.pop(name)
        logger.debug("worker %s stopped (sig=%s)", name, sig[:40])

    try:
        while not stop_event.is_set():
            try:
                current_cfg = load_config(config_path)
            except ConfigError as e:
                logger.error("重新加载配置失败（非网络错误，停止而不无限重试）: %s", e)
                exit_code = 1
                break

            sig_obj = {
                "hub_url": current_cfg["hub_url"],
                "peer": current_cfg["peer"],
                "token_env": current_cfg["token_env"],
                "channels": current_cfg["channels"],
            }
            sig = json.dumps(sig_obj, sort_keys=True, ensure_ascii=False)
            if sig != config_sig:
                # 停止已移除/变更的 worker
                for name in list(workers.keys()):
                    if name not in current_cfg["channels"]:
                        stop_worker(name)
                    else:
                        old_sig = workers[name][0]
                        new_sig = worker_signature(current_cfg, name)
                        if old_sig != new_sig:
                            stop_worker(name)
                ctx = make_context(current_cfg)
                for name, binding in current_cfg["channels"].items():
                    if name not in workers:
                        worker = ChannelWorker(name, binding, ctx)
                        workers[name] = (
                            worker_signature(current_cfg, name),
                            worker,
                        )
                        worker.start()
                config_sig = sig
                if current_cfg["channels"]:
                    logger.info(
                        "已启动/更新通道 worker: %s（共 %d 个）",
                        sorted(current_cfg["channels"].keys()),
                        len(workers),
                    )
                else:
                    logger.info("当前没有绑定通道，等待配置变更（可随时运行 bind）")

            if workers and not any(worker.is_alive() for _, worker in workers.values()):
                failures = {name: worker.failure or "worker 意外结束"
                            for name, (_, worker) in workers.items()}
                logger.error("全部 channel 已失败，relay up 退出 1（不空守护）: %s", failures)
                exit_code = 1
                break
            lease.update(phase="running", channels={
                name: {"phase": "running" if worker.is_alive() else "failed", "error": worker.failure}
                for name, (_, worker) in workers.items()
            })
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        # 先同时停止所有 worker，再逐一回收，避免串行 join 期间其它 child 继续工作。
        for _, worker in workers.values():
            worker.request_stop()
        for name in list(workers.keys()):
            try:
                stop_worker(name)
            except Exception as exc:
                exit_code = 1
                logger.error("停止 worker 失败: %s", exc)
        lease.__exit__(None, None, None)
        restore_signals(previous_signals)
        logger.info("relay up stopped")
    return exit_code


def cmd_stop(args):
    _config_path, state_path = _resolve_paths(args)
    pid_file = args.pid_file or state_path + ".up.pid"
    result = ProcessLease.request_stop(pid_file)
    if getattr(args, "as_json", False):
        _print_json(result)
    else:
        print(f"relay stop: {result['state']}（仅向匹配实例提交停止请求，未 kill PID）")
    return 0


def cmd_tunnel(args):
    from relay_tunnel import TunnelSupervisor, build_ssh_argv, open_tunnel_log
    config_path, _state_path = _resolve_paths(args)
    pid_file = args.pid_file or os.path.join(os.path.dirname(config_path), "tunnel.pid")
    if args.action in ("status", "stop"):
        result = (ProcessLease.request_stop(pid_file) if args.action == "stop"
                  else ProcessLease.status(pid_file))
        if getattr(args, "as_json", False):
            _print_json(result)
        else:
            print(f"tunnel: {result['state']} supervisor_pid={result.get('supervisor_pid')} "
                  f"child_pid={result.get('child_pid')} phase={result.get('phase')} "
                  f"pid_file={result['pid_file']} log={result.get('log') or 'unknown'}")
            if result.get("error"):
                print(f"  原因: {result['error']}")
        return 0
    if not args.ssh_host:
        raise ConfigError("tunnel run 必须显式指定 --ssh-host")
    argv = build_ssh_argv(args)
    if not math.isfinite(args.stable_after) or args.stable_after <= 0:
        raise ConfigError("--stable-after 必须是有限正数")
    stop_event = threading.Event()
    previous = install_stop_signals(stop_event)
    log_path = args.log_file or os.path.join(os.path.dirname(config_path), "tunnel.log")
    try:
        with ProcessLease(pid_file, stop_event, kind="tunnel", log=logger) as lease:
            with open_tunnel_log(log_path) as handle:
                lease.update(log=handle.name)
                return TunnelSupervisor(argv, stop_event, lease, handle, stable_after=args.stable_after).run()
    finally:
        restore_signals(previous)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orca_relay.py",
        description="orca-session-relay 本机桥接端：在显式白名单内把本机 Orca Chat Session 经 relay-host hub 双向互通",
    )

    def add_common(p: argparse.ArgumentParser, suppress: bool = False) -> None:
        default = argparse.SUPPRESS if suppress else None
        p.add_argument(
            "--config",
            default=default,
            help="本地配置文件路径（默认 ~/.orca-relay/config.json，或 $ORCA_RELAY_CONFIG）",
        )
        p.add_argument(
            "--state",
            default=default,
            help="状态游标文件路径（默认配置文件同目录的 state.json）",
        )
        p.add_argument(
            "--json",
            dest="as_json",
            action="store_true",
            default=argparse.SUPPRESS if suppress else False,
            help="以 JSON 输出结果",
        )
        p.add_argument(
            "--verbose",
            "-v",
            dest="verbose",
            action="store_true",
            default=argparse.SUPPRESS if suppress else False,
            help="输出调试日志",
        )

    add_common(parser)
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    p_init = sub.add_parser("init", help="初始化本地配置（不保存明文 token）")
    add_common(p_init, suppress=True)
    p_init.add_argument("--hub-url", required=True, help="hub 地址，如 http://127.0.0.1:18765")
    p_init.add_argument("--peer", required=True, help="本机在 hub 上的 peer 名称")
    p_init.add_argument(
        "--token-env", required=True, help="保存本机 Bearer Token 的环境变量名，如 ORCA_RELAY_TOKEN"
    )
    p_init.add_argument("--force", action="store_true", help="覆盖已存在配置（保留已有通道绑定）")
    p_init.set_defaults(func=cmd_init)

    p_bind = sub.add_parser("bind", help="绑定白名单 Channel 到本机 kind==chat 的 Orca Session")
    add_common(p_bind, suppress=True)
    p_bind.add_argument("channel", help="频道名（字母/数字/下划线/点/连字符）")
    p_bind.add_argument("session", help="orca_session_id:<uuid> 或裸 <uuid>")
    p_bind.add_argument("--mode", choices=["auto", "prefix"], default="auto", help="转发模式（默认 auto）")
    p_bind.add_argument("--prefix", default=DEFAULT_PREFIX, help=f"prefix 模式匹配前缀（默认 {DEFAULT_PREFIX}）")
    p_bind.add_argument(
        "--max-hops",
        type=int,
        default=0,
        help="可选跳数安全阀：0 表示不限跳数（默认）；正整数表示 hop >= 该值即不再注入",
    )
    p_bind.set_defaults(func=cmd_bind)

    p_unbind = sub.add_parser("unbind", help="解绑 Channel（移除配置与本地状态）")
    add_common(p_unbind, suppress=True)
    p_unbind.add_argument("channel")
    p_unbind.set_defaults(func=cmd_unbind)

    p_list = sub.add_parser("list", help="列出已绑定 Channel 与游标状态")
    add_common(p_list, suppress=True)
    p_list.set_defaults(func=cmd_list)

    p_pause = sub.add_parser("pause", help="急停 Channel（本地暂停 + 通知 hub 暂停）")
    add_common(p_pause, suppress=True)
    p_pause.add_argument("channel")
    p_pause.set_defaults(func=cmd_pause)

    p_resume = sub.add_parser("resume", help="恢复 Channel（hub 恢复 + 清除本地暂停）")
    add_common(p_resume, suppress=True)
    p_resume.add_argument("channel")
    p_resume.set_defaults(func=cmd_resume)

    p_status = sub.add_parser("status", help="查看 Channel 本地游标与 hub 状态")
    add_common(p_status, suppress=True)
    p_status.add_argument("channel", nargs="?", default=None)
    p_status.set_defaults(func=cmd_status)

    p_up = sub.add_parser("up", help="启动本机守护同步循环")
    add_common(p_up, suppress=True)
    p_up.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL, help="轮询间隔秒（默认 2.0）")
    p_up.add_argument("--wait-timeout", type=float, default=DEFAULT_WAIT_TIMEOUT, help="单次 orca agent wait 超时秒（默认 600，最大 600）")
    p_up.add_argument("--total-wait", type=float, default=DEFAULT_TOTAL_WAIT, help="单个注入等待总超时秒（默认 3600）")
    p_up.add_argument("--once", action="store_true", help="只执行一轮同步后退出（调试用）")
    p_up.add_argument("--pid-file", default=None, help="supervisor 租约/PID 记录（默认 STATE.up.pid）")
    p_up.set_defaults(func=cmd_up)

    p_stop = sub.add_parser("stop", help="通过实例租约停止本机 up（不向不可信 PID 发信号）")
    add_common(p_stop, suppress=True)
    p_stop.add_argument("--pid-file", default=None)
    p_stop.set_defaults(func=cmd_stop)

    p_tunnel = sub.add_parser("tunnel", help="SSH loopback 隧道保活、指数重拉、状态与停止")
    add_common(p_tunnel, suppress=True)
    p_tunnel.add_argument("action", choices=["run", "status", "stop"], nargs="?", default="run")
    p_tunnel.add_argument("--ssh-host", default=None, help="显式 SSH host/alias")
    p_tunnel.add_argument("--ssh-command", default="ssh", help="SSH executable（不经 shell）")
    p_tunnel.add_argument("--ssh-port", type=int, default=22)
    p_tunnel.add_argument("--jump-host", default=None)
    p_tunnel.add_argument("--identity-file", default=None)
    p_tunnel.add_argument("--local-host", default="127.0.0.1")
    p_tunnel.add_argument("--local-port", type=int, default=18765)
    p_tunnel.add_argument("--remote-host", default="127.0.0.1")
    p_tunnel.add_argument("--remote-port", type=int, default=18765)
    p_tunnel.add_argument("--stable-after", type=float, default=60.0, help="连续运行多久重置退避（默认60秒，不代表hub健康）")
    p_tunnel.add_argument("--pid-file", default=None)
    p_tunnel.add_argument("--log-file", default=None)
    p_tunnel.set_defaults(func=cmd_tunnel)

    return parser


def configure_logging(verbose: bool, info: bool = False) -> None:
    level = logging.DEBUG if verbose else (logging.INFO if info else logging.WARNING)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("orca-relay").setLevel(level)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    verbose = bool(getattr(args, "verbose", False))
    configure_logging(verbose, info=(args.command in ("up", "tunnel")))
    try:
        return int(args.func(args))
    except (RelayError, OSError, ValueError, RuntimeError) as e:
        print(f"错误: {e}", file=sys.stderr)
        if verbose:
            traceback.print_exc()
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
