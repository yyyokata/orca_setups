"""Mock Orca CLI 的状态存储与测试辅助函数。

仅用于 tests/ 下的单测与端到端测试，不触碰真实 Orca。
状态文件用 fcntl.flock 互斥，JSON 写入采用 tmp + os.replace 原子替换。
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time


def bump_ts(old, min_value=None) -> int:
    now = int(time.time() * 1000)
    value = max(now, int(old or 0) + 1)
    if min_value is not None:
        value = max(value, int(min_value))
    return value


def session_key(raw: str) -> str:
    s = str(raw or "").strip()
    prefix = "orca_session_id:"
    if s.lower().startswith(prefix):
        s = s[len(prefix):]
    return s.strip().lower()


def make_agent(
    session_uuid: str,
    *,
    kind: str = "chat",
    state: str = "done",
    updated_at: int = 1000,
    last_assistant_message: str = "",
    entries=None,
    script=None,
    name: str = "",
    hidden_from_list: bool = False,
) -> dict:
    return {
        "orcaSessionId": str(session_uuid),
        "kind": kind,
        "state": state,
        "updatedAt": int(updated_at),
        "lastAssistantMessage": last_assistant_message,
        "entries": list(entries) if entries is not None else [],
        "script": list(script) if script is not None else [],
        "name": name,
        "hidden_from_list": bool(hidden_from_list),
    }


def create_state_file(path: str, agents: list[dict]) -> None:
    data = {
        "agents": {session_key(a["orcaSessionId"]): a for a in agents},
        "requests": {},
        "retry_map": {},
        "calls": [],
        "counter": 0,
    }
    _atomic_write_json(path, data)


def _atomic_write_json(path: str, data: dict) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".mock-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def locked_state(path: str, write: bool = True):
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    lock_fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        else:
            data = {
                "agents": {},
                "requests": {},
                "retry_map": {},
                "calls": [],
                "counter": 0,
            }
        yield data
        if write:
            _atomic_write_json(path, data)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def read_state(path: str) -> dict:
    with locked_state(path, write=False) as data:
        return data


def find_agent_data(data: dict, session_id: str) -> dict | None:
    return data.get("agents", {}).get(session_key(session_id))


def set_script(path: str, session_id: str, script: list) -> None:
    with locked_state(path, write=True) as data:
        agent = find_agent_data(data, session_id)
        if agent is None:
            raise KeyError(f"mock agent not found: {session_id}")
        agent["script"] = list(script)


def human_turn(
    path: str,
    session_id: str,
    user_text: str,
    assistant_text: str | None = None,
    *,
    include_assistant_entry: bool = True,
    tool_entries: int = 0,
    last_assistant_message: str | None = None,
    updated_at: int | None = None,
) -> dict:
    """模拟本机人类在 Session 中发起一轮对话并得到助手回复。"""
    with locked_state(path, write=True) as data:
        agent = find_agent_data(data, session_id)
        if agent is None:
            raise KeyError(f"mock agent not found: {session_id}")
        agent["entries"].append({"kind": "message", "role": "user", "text": user_text})
        if include_assistant_entry and assistant_text is not None:
            agent["entries"].append(
                {"kind": "message", "role": "assistant", "text": assistant_text}
            )
        for i in range(int(tool_entries)):
            agent["entries"].append(
                {
                    "kind": "tool",
                    "name": f"tool_{i}",
                    "input": {"index": i},
                    "output": "ok",
                }
            )
        if last_assistant_message is not None:
            agent["lastAssistantMessage"] = last_assistant_message
        elif assistant_text is not None:
            agent["lastAssistantMessage"] = assistant_text
        agent["updatedAt"] = bump_ts(agent.get("updatedAt"), updated_at)
        agent["state"] = "done"
        return dict(agent)


def get_calls(path: str, cmd: str | None = None, session_id: str | None = None) -> list[dict]:
    data = read_state(path)
    calls = data.get("calls", [])
    if cmd is not None:
        calls = [c for c in calls if c.get("cmd") == cmd]
    if session_id is not None:
        key = session_key(session_id)
        calls = [c for c in calls if session_key(c.get("session") or "") == key]
    return calls


def get_agent(path: str, session_id: str) -> dict:
    data = read_state(path)
    agent = find_agent_data(data, session_id)
    if agent is None:
        raise KeyError(f"mock agent not found: {session_id}")
    return agent


def get_request_states(path: str) -> dict:
    return read_state(path).get("requests", {})
