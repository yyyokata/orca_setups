#!/usr/bin/env python3
"""Mock `orca` CLI for orca-session-relay tests.

模拟已核实的本机 Orca CLI 契约：
- orca agent list --json
- orca agent read <orca_session_id:...> --limit 100 --json
- orca agent send <orca_session_id:...> <text> --retry-request <uuid> --json
- orca agent wait <request-id> --timeout <sec> --json

状态存放在环境变量 MOCK_ORCA_STATE 指向的 JSON 文件中。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid

from orca_mock_lib import (
    bump_ts,
    find_agent_data,
    locked_state,
    session_key,
)

MAX_CALL_LOG = 1000
MAX_CALL_TEXT = 4000
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


def _log_call(data: dict, entry: dict) -> None:
    calls = data.setdefault("calls", [])
    calls.append(entry)
    if len(calls) > MAX_CALL_LOG:
        del calls[: len(calls) - MAX_CALL_LOG]


def _find_agent(data: dict, session_id: str):
    return find_agent_data(data, session_id)


def _error(message: str) -> dict:
    return {"ok": False, "error": message}


def _send_result(agent: dict, request_id: str, *, replayed: bool, delivery: str) -> dict:
    """真实 orca agent send --json 契约。"""
    return {
        "ok": True,
        "result": {
            "status": "accepted",
            "receipt": {
                "v": 1,
                "kind": agent.get("kind") or "chat",
                "orcaSessionId": agent.get("orcaSessionId"),
                "requestId": request_id,
                "delivery": delivery,
            },
            "mutation": {"requestId": request_id, "replayed": replayed},
        },
    }


def _wait_result(
    agent: dict,
    request_id: str,
    status: str,
    *,
    outcome: str | None = None,
    turn: str | None = None,
    stage: str | None = None,
    reason: str | None = None,
    message: str | None = None,
) -> dict:
    """真实 orca agent wait --json 契约。"""
    result: dict = {
        "requestId": request_id,
        "orcaSessionId": agent.get("orcaSessionId"),
        "status": status,
    }
    if outcome is not None:
        result["outcome"] = outcome
    if turn is not None:
        result["turn"] = turn
    if stage is not None:
        result["stage"] = stage
    if reason is not None:
        result["reason"] = reason
    if message is not None:
        result["message"] = message
    return {"ok": True, "result": result}


def _handle_list(data: dict) -> tuple[dict, int]:
    _log_call(data, {"cmd": "list"})
    agents = []
    for agent in data.get("agents", {}).values():
        if agent.get("hidden_from_list"):
            continue
        agents.append(
            {
                "orcaSessionId": agent.get("orcaSessionId"),
                "kind": agent.get("kind"),
                "state": agent.get("state"),
                "updatedAt": agent.get("updatedAt"),
                "lastAssistantMessage": agent.get("lastAssistantMessage", ""),
                "name": agent.get("name", ""),
            }
        )
    return {"ok": True, "result": {"agents": agents}}, 0


def _handle_read(data: dict, session_id: str, limit: int) -> tuple[dict, int]:
    agent = _find_agent(data, session_id)
    _log_call(data, {"cmd": "read", "session": session_id, "limit": limit})
    if agent is None:
        return _error(f"No agent {session_id} on this Orca."), 1
    limit = max(1, min(int(limit), 100))
    entries = list(agent.get("entries", []))[-limit:]
    return {
        "ok": True,
        "result": {
            "orcaSessionId": agent.get("orcaSessionId"),
            "kind": agent.get("kind"),
            "agent": "claude",
            "source": "chat",
            "entries": entries,
            "limited": len(agent.get("entries", [])) > limit,
            "state": agent.get("state"),
        },
    }, 0


def _handle_send(
    data: dict, session_id: str, text: str, retry_request: str
) -> tuple[dict, int]:
    agent = _find_agent(data, session_id)
    _log_call(
        data,
        {
            "cmd": "send",
            "session": session_id,
            "text": text[:MAX_CALL_TEXT],
            "retry_request": retry_request,
        },
    )
    if retry_request and not UUID_RE.match(retry_request):
        return _error(
            "--retry-request must be the UUID Orca reported for the original request; "
            "pass it exactly as printed, or omit the flag to start a new request."
        ), 1
    if agent is None:
        return _error(f"agent_session_identity_required: No chat with session id {session_id} on this host."), 1
    if agent.get("kind") != "chat":
        return _error(
            f"agent send is only supported for chat sessions (kind={agent.get('kind')!r})"
        ), 1

    requests = data.setdefault("requests", {})
    if retry_request:
        # 真实 CLI 契约：--retry-request 是“只重放”语义，不会首次发送；
        # 没有对应回执时返回 retry_not_replayable 并拒绝发送。
        prev = requests.get(retry_request)
        if prev is None:
            return {
                "ok": False,
                "error": {
                    "code": "retry_not_replayable",
                    "message": (
                        f"Mutation request {retry_request} has no receipt to replay; "
                        "it may already have taken effect, so it was not run again."
                    ),
                    "data": {
                        "requestId": retry_request,
                        "reason": "receipt_absent",
                        "effectsApplied": False,
                    },
                },
            }, 1
        return _send_result(
            agent,
            retry_request,
            replayed=True,
            delivery=prev.get("delivery") or "admitted_submitted",
        ), 0

    rid = str(uuid.uuid4())
    delivery = "admitted_queued" if agent.get("state") == "working" else "admitted_submitted"

    script = agent.get("script") or []
    script_item = script.pop(0) if script else {"reply": "ack"}
    if isinstance(script_item, str):
        script_item = {"reply": script_item}
    if not isinstance(script_item, dict):
        script_item = {"reply": str(script_item)}
    agent["script"] = script

    agent.setdefault("entries", []).append(
        {"kind": "message", "role": "user", "text": text}
    )
    agent["state"] = "working"
    agent["updatedAt"] = bump_ts(agent.get("updatedAt"))

    requests[rid] = {
        "sessionKey": session_key(session_id),
        "sessionId": session_id,
        "text": text,
        "script": script_item,
        "delivery": delivery,
        "resolved": False,
        "outcome": None,
        "turn": None,
        "wait_calls": 0,
    }
    return _send_result(agent, rid, replayed=False, delivery=delivery), 0


def _apply_script_reply(agent: dict, script: dict) -> None:
    reply = script.get("reply")
    if reply is not None:
        if script.get("include_assistant_entry", True):
            agent.setdefault("entries", []).append(
                {"kind": "message", "role": "assistant", "text": str(reply)}
            )
        agent["lastAssistantMessage"] = str(reply)
    for i in range(int(script.get("tool_entries_after") or 0)):
        agent.setdefault("entries", []).append(
            {
                "kind": "tool",
                "name": f"tool_{i}",
                "input": {"index": i},
                "output": "ok",
            }
        )
    agent["state"] = "done"
    agent["updatedAt"] = bump_ts(agent.get("updatedAt"))


def _handle_wait(data: dict, request_id: str, timeout: int) -> tuple[dict, int]:
    _log_call(data, {"cmd": "wait", "request_id": request_id, "timeout": timeout})
    req = data.setdefault("requests", {}).get(request_id)
    if req is None:
        return _error(f"request not found: {request_id}"), 1
    agent = data.get("agents", {}).get(req.get("sessionKey"))
    if agent is None:
        return _error("session for request no longer exists"), 1

    if req.get("resolved"):
        status = req.get("final_status") or "done"
        if status == "done":
            return _wait_result(
                agent,
                request_id,
                "done",
                outcome=req.get("outcome") or "success",
                turn=req.get("turn") or "own",
            ), 0
        return _wait_result(
            agent, request_id, status, reason=req.get("reason") or "scripted"
        ), 1

    script = req.get("script") or {}
    req["wait_calls"] = int(req.get("wait_calls", 0)) + 1
    timed_out_calls = int(script.get("timed_out_calls") or 0)
    if req["wait_calls"] <= timed_out_calls:
        return _wait_result(
            agent, request_id, "timed_out", stage=script.get("timeout_stage") or "turn_running"
        ), 2

    wait_status = script.get("wait_status")
    if wait_status and wait_status != "done":
        req["resolved"] = True
        req["final_status"] = wait_status
        reason = script.get("reason") or "scripted"
        req["reason"] = reason
        message = script.get("message")
        if wait_status == "refused" and message is None:
            message = "scripted refusal"
        return _wait_result(
            agent, request_id, wait_status, reason=reason, message=message
        ), 1

    outcome = str(script.get("outcome") or "success")
    turn = str(script.get("turn") or "own")
    if outcome == "success":
        _apply_script_reply(agent, script)
    else:
        # 真实 CLI：status=done 且 outcome != success 时仍退出 0，但没有可回传的回答
        if script.get("reply") is not None:
            _apply_script_reply(agent, script)
        else:
            agent["state"] = "done"
            agent["updatedAt"] = bump_ts(agent.get("updatedAt"))
    req["resolved"] = True
    req["final_status"] = "done"
    req["outcome"] = outcome
    req["turn"] = turn
    return _wait_result(agent, request_id, "done", outcome=outcome, turn=turn), 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orca", add_help=True)
    sub = parser.add_subparsers(dest="group", metavar="<group>")
    sub.required = True
    agent = sub.add_parser("agent")
    actions = agent.add_subparsers(dest="action", metavar="<action>")
    actions.required = True

    p_list = actions.add_parser("list")
    p_list.add_argument("--json", action="store_true")

    p_read = actions.add_parser("read")
    p_read.add_argument("session")
    p_read.add_argument("--limit", type=int, default=100)
    p_read.add_argument("--json", action="store_true")

    p_send = actions.add_parser("send")
    p_send.add_argument("session")
    p_send.add_argument("text")
    p_send.add_argument("--retry-request", default=None)
    p_send.add_argument("--json", action="store_true")

    p_wait = actions.add_parser("wait")
    p_wait.add_argument("request_id")
    p_wait.add_argument("--timeout", type=int, default=60)
    p_wait.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_path = os.environ.get("MOCK_ORCA_STATE")
    if not state_path:
        print(json.dumps(_error("MOCK_ORCA_STATE is not set")), flush=True)
        return 1

    with locked_state(state_path, write=True) as data:
        if args.group == "agent" and args.action == "list":
            payload, code = _handle_list(data)
        elif args.group == "agent" and args.action == "read":
            payload, code = _handle_read(data, args.session, args.limit)
        elif args.group == "agent" and args.action == "send":
            payload, code = _handle_send(
                data, args.session, args.text, args.retry_request or ""
            )
        elif args.group == "agent" and args.action == "wait":
            payload, code = _handle_wait(data, args.request_id, args.timeout)
        else:  # pragma: no cover
            payload, code = _error("unsupported command"), 1
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
