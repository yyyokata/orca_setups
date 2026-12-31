#!/usr/bin/env python3
"""0-Token broadcast pack builder backed by shared SQLite ledger (<= 44000 bytes).

Reads the shared mr_item_ledger.sqlite (0 cli-tool calls when fresh), bot-items.sqlite,
optional improvement ledger and health snapshot.  Emits a compact Markdown pack plus an
atomic single-delivery manifest.  This script NEVER writes broadcast_seen or any ledger
state; only mr_ledger.py mark-broadcast advances the SQLite watermark.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

BOT_HOME = os.environ.get("ORCA_BOT_HOME") or os.path.expanduser("~/.orca/bots/bot")
DEFAULT_OUT = os.path.join(BOT_HOME, "patrol", "latest_broadcast_pack.md")
DEFAULT_SNAP = os.path.join(BOT_HOME, "patrol", "latest_health_snapshot.json")
DEFAULT_LEDGER_DB = os.environ.get("ORCA_MR_LEDGER_DB") or os.path.expanduser(
    "~/.orca/state/mr_item_ledger.sqlite"
)
LEDGER_MAX_AGE_S = 2700.0
ORCA_BIN = os.environ.get("ORCA_CLI_COMMAND") or (
    os.path.expanduser("~/.orca/cli/bin/orca")
    if os.path.exists(os.path.expanduser("~/.orca/cli/bin/orca"))
    else "orca"
)
OWNER = "maintainer.0000"
TZ = dt.timezone(dt.timedelta(hours=8))
MAX_BYTES = 44000
DEFAULT_WINDOW_MS = 2 * 3600 * 1000
WORKER_BOTS = ("Planner", "Lead", "Utility")
WORKER_ENV_STRIP = ("ORCA_BOT_TOOLS_TOKEN", "ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN")
_TRUNC = {"count": 0}
ANCIENT_TORCH_DAYS = 30
DEFAULT_IMPROVEMENT_LEDGER = os.environ.get("ORCA_IMPROVEMENT_LEDGER_PACK") or os.path.expanduser(
    "~/.orca/state/improvement_ledger_pack.md"
)
IMPROVEMENT_LEDGER_STALE_S = 86400.0
DELIVERY_STATE_SLOT_FMT = "%Y-%m-%d %H:%M"


def _load_mr_ledger():
    env = os.environ.get("ORCA_MR_LEDGER_MODULE") or ""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = ([env] if env else []) + [
        os.path.join(here, "mr_ledger.py"),
        os.path.expanduser("~/.orca/bots/shared-rules/mr_ledger.py"),
    ]
    for p in candidates:
        if not p or not os.path.exists(p):
            continue
        try:
            import importlib.util

            spec = importlib.util.spec_from_file_location("_mr_ledger_shared", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        except Exception:
            continue
    return None


MR_LEDGER = _load_mr_ledger()

STATIC_REPOS = [
    ("mt", "org-a/project-a", 40, None),
    ("sk", "org-a/shared-skills", 25, None),
    ("to", "org-a/torch", 30, OWNER),
    ("er", "org-a/erdos", 20, OWNER),
]
REPO_SIZES = {"org-a/project-a": 40, "org-a/shared-skills": 25, "org-a/torch": 30, "org-a/erdos": 20}


def _load_repos() -> list[tuple[str, str, int, str | None]]:
    out: list[tuple[str, str, int, str | None]] = []
    cfg = getattr(MR_LEDGER, "_CFG", None) if MR_LEDGER is not None else None
    repos = cfg.get("repos") if isinstance(cfg, dict) else None
    if isinstance(repos, list):
        for r in repos:
            if not isinstance(r, dict):
                continue
            rp = str(r.get("repo") or "").strip()
            if not rp:
                continue
            code = str(r.get("code") or rp.split("/")[-1][:2] or "mr").strip()
            au = r.get("author")
            author = str(au).strip() if isinstance(au, str) and au.strip() else None
            out.append((code, rp, REPO_SIZES.get(rp, 30), author))
    have = {rp for _, rp, _, _ in out}
    for tup in STATIC_REPOS:
        if tup[1] not in have:
            out.append(tup)
            have.add(tup[1])
    return out


REPOS = _load_repos()
REPO_TO_SPEC = {rp: (code, au) for code, rp, _, au in REPOS}
REPO_ORDER = {rp: idx for idx, (_, rp, _, _) in enumerate(REPOS)}


def _js(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


_KEEP_TOKEN_RE = re.compile(
    r"https?://[^\s)\]|]+|[A-Za-z0-9_.-]+!\d+(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])!\d+(?![A-Za-z0-9_])|(?i:(?<![A-Za-z])(?:issue|pr|mr)\s*#\d+(?:\s*/\s*#\d+)*)"
)


def _strip_internal_ids(seg: str) -> str:
    seg = re.sub(r"[（(]\s*Item\s*#?\d+\s*[）)]", " ", seg, flags=re.I)
    seg = re.sub(r"见\s*Item\s*#?\d+", " ", seg, flags=re.I)
    seg = re.sub(r"(?i)(?<![A-Za-z0-9_./\\-])Item\s*#?\d+(?![A-Za-z0-9_]|[._\\-][A-Za-z0-9_])", " ", seg)
    seg = re.sub(r"(?i)(?<![A-Za-z0-9_])ctx_[A-Za-z0-9]+", " ", seg)
    seg = re.sub(r"(?i)(?<![A-Za-z0-9_])dispatch(?:_id|Id)?\s*[:=]\s*[A-Za-z0-9_.:-]+", " ", seg)
    seg = re.sub(r"(?i)(?<![A-Za-z0-9_])id\s*[:=：]\s*\d+", " ", seg)
    seg = re.sub(r"(?<![A-Za-z0-9_])#\s*\d+(?!\d)", " ", seg)
    return seg


def _sanitize_human_text(val: Any) -> str:
    """Unified human-text cleaner: strip machine labels, internal item ids and dispatch refs.

    Legitimate repo!iid and URL tokens are protected verbatim.
    """
    s = re.sub(r"\x1b\[[0-9;]*m", "", str(val if val is not None else ""))
    s = re.sub(r"\[(?:scope|review|tier|action|m)\s*:[^\]]*\]", " ", s, flags=re.I)
    s = re.sub(r"(?:^|[\s|])\[?(?:scope|review|tier|action|m)\s*:\s*[A-Za-z0-9_.-]+\]?(?=\s|\||$)", " ", s, flags=re.I)
    parts, pos = [], 0
    for m in _KEEP_TOKEN_RE.finditer(s):
        parts.append(_strip_internal_ids(s[pos:m.start()]))
        parts.append(m.group(0))
        pos = m.end()
    parts.append(_strip_internal_ids(s[pos:]))
    out = "".join(parts)
    out = re.sub(r"[（(]\s*[）)]", " ", out)
    out = " ".join(out.split()).replace("|", "/").replace("`", "'")
    return out


def _clean(val: Any, max_chars: int = 80) -> str:
    s = _sanitize_human_text(val)
    return s if max_chars <= 0 or len(s) <= max_chars else s[: max(0, max_chars - 1)] + "…"


def _bclip(val: Any, max_bytes: int) -> str:
    s = _sanitize_human_text(val)
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s
    _TRUNC["count"] += 1
    return b[: max(0, max_bytes - 3)].decode("utf-8", "ignore").rstrip() + "…"


def _iso_ms(val: Any) -> int | None:
    if not val:
        return None
    try:
        t = dt.datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return int(t.timestamp() * 1000)
    except Exception:
        return None


def _cst_day_start_ms(now_ms: int) -> int:
    return int(dt.datetime.fromtimestamp(now_ms / 1000.0, TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def _cst_yesterday_2150_ms(now_ms: int) -> int:
    now_local = dt.datetime.fromtimestamp(now_ms / 1000.0, TZ)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    return int((today_start - dt.timedelta(days=1) + dt.timedelta(hours=21, minutes=50)).timestamp() * 1000)


def _merged_ts_ms(r: dict[str, Any]) -> int:
    return (_iso_ms(r.get("merged_at")) or 0) or (_iso_ms(r.get("updated_at")) or 0)


def _age(start_ms: int | None, now_ms: int) -> str:
    if not start_ms:
        return "?"
    h = max(0.0, (now_ms - start_ms) / 3_600_000.0)
    return f"{h / 24:.1f}d" if h >= 24 else f"{h:.1f}h"


def _sh(cmd: list[str], end: float, cap: float = 15.0, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    left = end - time.monotonic()
    if left < 0.4:
        return 124, "", "deadline_exhausted"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=min(cap, left - 0.1), env=env)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout>{min(cap, left):.0f}s"
    except Exception as exc:
        return 125, "", f"{type(exc).__name__}: {exc}"


def _bot_names() -> dict[str, str]:
    out: dict[str, str] = {}
    for p in glob.glob(os.path.join(os.path.dirname(BOT_HOME), "*/bot.json")):
        try:
            d = json.loads(Path(p).read_text(encoding="utf-8"))
            if d.get("id") and d.get("name"):
                out[str(d["id"])] = str(d["name"])
        except Exception:
            pass
    return out


def _parse_wait_tag(note: str) -> dict[str, Any]:
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "parse_wait_tag"):
        try:
            return MR_LEDGER.parse_wait_tag(note)
        except Exception:
            pass
    return {"kind": "", "until": "", "mr": "", "mrs": "", "reason": "", "kvs": {}}


def _strip_wait_tag(note: str) -> str:
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "_strip_wait_tag"):
        try:
            return MR_LEDGER._strip_wait_tag(note)
        except Exception:
            pass
    s = re.sub(r"\[(?:wait|handoff):[^\]]*\]", " ", note or "", flags=re.I)
    return " ".join(s.split())


def _extract_question(raw: str) -> str:
    d = _js(raw or "")
    if not isinstance(d, dict):
        return ""
    for k in ("question", "text", "prompt", "note", "message"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return _clean(v, 90)
    return ""


def _uname(x: Any) -> str:
    if isinstance(x, str):
        return x.split("@", 1)[0].strip()
    if isinstance(x, dict):
        u = x.get("user") if isinstance(x.get("user"), dict) else {}
        for v in (x.get("username"), x.get("login"), x.get("user_name"), u.get("username")):
            if isinstance(v, str) and v.strip():
                return v.split("@", 1)[0].strip()
    return ""


def _ts_ms(v: Any) -> int:
    try:
        t = int(v or 0)
    except Exception:
        return 0
    return t * 1000 if 0 < t < 10**11 else t


def _fallback_event_meta(con: sqlite3.Connection, uid: str, status: str, wait_note: str) -> dict[str, Any]:
    raw = _strip_wait_tag(wait_note or "")
    return {
        "latest_event_id": 0,
        "summary": raw,
        "blocker": "",
        "next_step": "",
        "comment_texts": [],
        "wait_note_raw": raw,
        "recent_events": [],
    }


def _fetch_items(db_path: str, now_ms: int, names: dict[str, str], anomalies: list[str]):
    try:
        con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        active = [
            dict(r)
            for r in con.execute(
                "SELECT uid,number,owner_bot_id,status,title,wait_event,question_event,last_activity_at "
                "FROM items WHERE status IN ('needs_you','working','waiting','planned') "
                "ORDER BY CASE status WHEN 'needs_you' THEN 0 WHEN 'working' THEN 1 "
                "WHEN 'planned' THEN 2 ELSE 3 END, last_activity_at DESC"
            )
        ]
        closed = [
            dict(r)
            for r in con.execute(
                "SELECT number,owner_bot_id,status,title,closed_at FROM items "
                "WHERE status='done' AND closed_at>=? ORDER BY closed_at DESC LIMIT 40",
                (_cst_yesterday_2150_ms(now_ms),),
            )
        ]
        ev_ids = [r[k] for r in active for k in ("wait_event", "question_event") if r[k]]
        evm: dict[Any, dict[str, Any]] = {}
        if ev_ids:
            ph = ",".join("?" * len(ev_ids))
            evm = {
                r["id"]: dict(r)
                for r in con.execute("SELECT id,data,created_at FROM item_events WHERE id IN (" + ph + ")", ev_ids)
            }
        link_refs: dict[str, list[str]] = {}
        dispatch_refs: dict[str, list[str]] = {}
        uids = [str(r["uid"]) for r in active if r.get("uid")]
        if uids:
            ph = ",".join("?" * len(uids))
            for lr in con.execute(
                "SELECT item_uid,kind,ref FROM item_links WHERE item_uid IN (" + ph + ") AND kind IN ('pr','url','dispatch')",
                uids,
            ):
                ref = str(lr["ref"] or "").strip()
                if not ref:
                    continue
                if str(lr["kind"]) == "dispatch":
                    dispatch_refs.setdefault(str(lr["item_uid"]), []).append(ref)
                else:
                    link_refs.setdefault(str(lr["item_uid"]), []).append(ref)
        latest_ts_by_uid: dict[str, int] = {}
        ev_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(item_events)")}
        if uids and {"item_uid", "created_at"} <= ev_cols:
            ph = ",".join("?" * len(uids))
            try:
                for tr in con.execute(
                    "SELECT item_uid, MAX(created_at) AS ts FROM item_events WHERE item_uid IN (" + ph + ") GROUP BY item_uid",
                    uids,
                ):
                    latest_ts_by_uid[str(tr["item_uid"])] = _ts_ms(tr["ts"])
            except Exception:
                pass
        event_meta: dict[str, dict[str, Any]] = {}
        event_meta_live: dict[str, bool] = {}
        for r in active:
            uid = str(r.get("uid") or "")
            if not uid:
                continue
            w = evm.get(r.get("wait_event"))
            wd = _js(w["data"]) if w else None
            wnote = wd.get("note", "") if isinstance(wd, dict) else ""
            meta = None
            live = False
            if MR_LEDGER is not None and hasattr(MR_LEDGER, "_item_event_meta"):
                try:
                    meta = MR_LEDGER._item_event_meta(con, uid, str(r["status"]), str(wnote or ""))
                    live = isinstance(meta, dict)
                except Exception as exc:
                    anomalies.append("item_event_meta异常:" + type(exc).__name__ + ":" + str(exc))
            if not live:
                meta = _fallback_event_meta(con, uid, str(r["status"]), str(wnote or ""))
            event_meta[uid] = meta
            event_meta_live[uid] = live
        con.close()
    except Exception as exc:
        anomalies.append("Items SQLite异常:" + type(exc).__name__ + ":" + str(exc))
        return [], []

    items = []
    for r in active:
        uid = str(r.get("uid") or "")
        w = evm.get(r["wait_event"])
        q = evm.get(r["question_event"])
        wd = _js(w["data"]) if w else None
        wnote = wd.get("note", "") if isinstance(wd, dict) else ""
        since_ms = _ts_ms((w or q or {}).get("created_at") or r["last_activity_at"] or now_ms)
        meta = event_meta.get(uid) or {}
        live_ok = bool(event_meta_live.get(uid))
        wait_note_raw = str(meta.get("wait_note_raw") or "").strip()
        if not live_ok:
            wait_note_raw = wait_note_raw or _strip_wait_tag(wnote or "")
        recent_events = meta.get("recent_events") if isinstance(meta.get("recent_events"), list) else []
        items.append(
            {
                "num": int(r["number"]),
                "uid": uid,
                "bot": names.get(r["owner_bot_id"], str(r["owner_bot_id"])[:6]),
                "status": str(r["status"]),
                "since_ms": since_ms,
                "age": _age(since_ms, now_ms),
                "title_raw": str(r["title"] or ""),
                "refs": " ".join(link_refs.get(uid, [])),
                "dispatch_refs": dispatch_refs.get(uid, []),
                "wait_note": str(wnote or ""),
                "wait_note_raw": wait_note_raw,
                "recent_events": recent_events,
                "latest_summary": str(meta.get("summary") or "").strip() or wait_note_raw,
                "blocker": str(meta.get("blocker") or "").strip(),
                "next_step": str(meta.get("next_step") or "").strip(),
                "latest_event_id": int(meta.get("latest_event_id") or 0),
                "latest_event_ts": int(latest_ts_by_uid.get(uid) or 0),
                "wait_ts": _ts_ms(w["created_at"]) if w else 0,
                "wait": wait_note_raw,
                "question": _extract_question(q["data"]) if q else "",
                "event_meta_live": live_ok,
            }
        )
    done_list = [
        {
            "num": r["number"],
            "bot": names.get(r["owner_bot_id"], "?"),
            "title": _sanitize_human_text(r["title"] or ""),
            "closed_at_ms": _ts_ms(r["closed_at"]),
        }
        for r in closed
    ]
    return items, done_list


def _parse_worker_items(arr: list[Any], bot: str, now_ms: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in arr:
        if not isinstance(i, dict) or i.get("state") != "working":
            continue
        raw_title = str(i.get("title") or "")
        src = i.get("source")
        if isinstance(src, dict):
            raw_source = str(src.get("title") or "")
        elif isinstance(src, str):
            raw_source = src
        else:
            raw_source = ""
        source_title = _sanitize_human_text(raw_source)
        started_ms = _ts_ms(i.get("startedAt"))
        human_title = _sanitize_human_text(raw_title) or source_title or "进行中"
        out.append(
            {
                "dispatch_id": str(i.get("dispatchId") or i.get("dispatch_id") or ""),
                "bot": bot,
                "title": human_title,
                "source_title": source_title,
                "raw_title": raw_title,
                "raw_source_title": raw_source,
                "started_ms": started_ms,
                "started": started_ms,
                "age": _age(started_ms, now_ms),
            }
        )
    return out


def _fetch_workers(end: float, now_ms: int | None = None) -> tuple[list[dict[str, Any]], str | None]:
    now_ms = now_ms or int(time.time() * 1000)
    workers: list[dict[str, Any]] = []
    errors: list[str] = []
    clean_env = os.environ.copy()
    for k in WORKER_ENV_STRIP:
        clean_env.pop(k, None)
    for bot in WORKER_BOTS:
        cmd = [ORCA_BIN, "bot", "work", "list", "--bot", bot, "--json"]
        rc, out, err = _sh(cmd, end, cap=6.0, env=clean_env)
        d = _js(out) if rc == 0 else None
        arr = d.get("result", {}).get("items") if isinstance(d, dict) and isinstance(d.get("result"), dict) else None
        if rc != 0 or not isinstance(arr, list):
            # Default-env fallback; never crash and never hide a missed collection.
            rc2, out2, err2 = _sh(cmd, end, cap=6.0, env=None)
            d2 = _js(out2) if rc2 == 0 else None
            arr2 = d2.get("result", {}).get("items") if isinstance(d2, dict) and isinstance(d2.get("result"), dict) else None
            if rc2 == 0 and isinstance(arr2, list):
                arr, rc, err = arr2, 0, ""
            else:
                msg = _sanitize_human_text(err or err2 or out or out2 or "empty")
                errors.append("workers采集失败(" + bot + ",rc=" + str(rc) + "/" + str(rc2) + " " + msg[:120] + ")")
                continue
        workers.extend(_parse_worker_items(arr, bot, now_ms))
    return workers, ("；".join(errors) if errors else None)


def _read_snapshot(path: str) -> dict[str, Any]:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        ts = str(d.get("timestamp") or "")
        t = dt.datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=TZ)
        age_m = (time.time() - t.timestamp()) / 60.0
        return {"data": d, "age_m": age_m, "stale": age_m > 70 or age_m < -10, "err": None}
    except Exception as exc:
        return {"data": None, "age_m": None, "stale": True, "err": type(exc).__name__ + ":" + str(exc)}


def _read_improvement_lines(path: str, now_ms: int) -> list[str]:
    if not path or not os.path.exists(path):
        return ["- 暂无台账文件"]
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return ["- 台账读取异常(" + type(exc).__name__ + ")"]
    lines = raw.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ["- 暂无活跃改进项"]
    ts_s: float | None = None
    for ln in lines:
        m = re.match(r"^>\s*更新:\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})(?:\s*\(([+-]\d{2}:\d{2})\))?", ln)
        if m:
            try:
                ts_s = dt.datetime.strptime(
                    m.group(1) + " " + (m.group(2) or "+08:00"), "%Y-%m-%d %H:%M %z"
                ).timestamp()
            except ValueError:
                ts_s = None
            break
    if ts_s is None:
        try:
            ts_s = os.path.getmtime(path)
        except OSError:
            ts_s = None
    if ts_s is not None and (now_ms / 1000.0) - ts_s > IMPROVEMENT_LEDGER_STALE_S:
        lines.insert(0, "- ⚠️ 台账已超24h未刷新")
    return lines


def _fetch_from_ledger(ledger_db: str, now_ms: int, max_age_s: float = LEDGER_MAX_AGE_S) -> dict[str, Any]:
    if not ledger_db or not os.path.exists(ledger_db):
        return {"err": "台账文件缺失"}
    try:
        mtimes = [os.path.getmtime(ledger_db)]
        wal = ledger_db + "-wal"
        if os.path.exists(wal):
            mtimes.append(os.path.getmtime(wal))
        file_mtime = max(mtimes)
        con = sqlite3.connect("file:" + ledger_db + "?mode=ro", uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
        open_rows = [dict(r) for r in con.execute("SELECT * FROM mrs WHERE state='open'")]
        today_start_ms = _cst_day_start_ms(now_ms)
        yesterday_2150_ms = _cst_yesterday_2150_ms(now_ms)
        merged_rows = []
        for r in con.execute("SELECT * FROM mrs WHERE state='merged'"):
            d = dict(r)
            if _merged_ts_ms(d) >= yesterday_2150_ms:
                merged_rows.append(d)
        meta_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(item_meta)")}
        meta_defaults = {
            "decided_note": "''",
            "decided_shas": "'{}'",
            "wait_kind": "''",
            "wait_until": "''",
            "wait_ts": "0",
            "wait_shas": "'{}'",
            "track": "''",
            "track_source": "''",
            "track_override": "''",
            "latest_event_id": "0",
            "latest_summary": "''",
            "blocker": "''",
            "next_step": "''",
            "title": "''",
            "wait_note": "''",
            "wait_note_raw": "''",
            "recent_events_json": "'[]'",
        }
        sel_cols = ["item_id", "workstream", "linked_mrs"] + [
            c if c in meta_cols else meta_defaults[c] + " AS " + c for c in meta_defaults
        ]
        item_meta = {
            int(r["item_id"]): dict(r) for r in con.execute("SELECT " + ",".join(sel_cols) + " FROM item_meta")
        }
        tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        broadcast_seen: dict[str, dict[str, Any]] = {}
        broadcast_seen_loaded = "broadcast_seen" in tables
        if broadcast_seen_loaded:
            for r in con.execute("SELECT * FROM broadcast_seen"):
                d = dict(r)
                broadcast_seen[str(d.get("entity_key") or "")] = d
        con.close()
    except Exception as exc:
        return {"err": "台账读取异常:" + type(exc).__name__ + ":" + str(exc)}

    if not open_rows:
        return {"err": "台账无open MR"}
    max_synced = max((int(r.get("last_synced_at") or 0) for r in open_rows), default=0)
    fresh_ts = max(file_mtime, float(max_synced))
    age_s = (now_ms / 1000.0) - fresh_ts
    if age_s > max_age_s or age_s < -600:
        return {"err": f"台账陈旧({age_s / 60:.0f}m>{max_age_s / 60:.0f}m)"}
    iid_repos: dict[int, set[str]] = {}
    open_iids_by_repo: dict[str, set[int]] = {}
    for r in open_rows:
        rp = str(r.get("repo") or "")
        iid = int(r["iid"])
        open_iids_by_repo.setdefault(rp, set()).add(iid)
        if rp in REPO_TO_SPEC:
            iid_repos.setdefault(iid, set()).add(rp)
    unique_open_iids = {iid: next(iter(s)) for iid, s in iid_repos.items() if len(s) == 1}
    latest_shown_at = max((int(v.get("last_shown_at") or 0) for v in broadcast_seen.values()), default=0)
    return {
        "err": None,
        "open_rows": open_rows,
        "merged_rows": merged_rows,
        "item_meta": item_meta,
        "broadcast_seen": broadcast_seen,
        "broadcast_seen_loaded": broadcast_seen_loaded,
        "latest_shown_at": latest_shown_at,
        "ledger_age_m": max(0, int(round(age_s / 60.0))),
        "unique_open_iids": unique_open_iids,
        "open_iids_by_repo": open_iids_by_repo,
    }


def _mr_list_live(code: str, repo: str, size: int, author: str | None, state: str, end: float):
    cmd = ["cli-tool", "ci-platform", "mr", "list", "-R", repo, "--state", state, "--page-size", str(size), "--json"]
    if state == "merged":
        cmd.extend(["--sort-by", "MergedAt", "--sort-order", "desc"])
    if author:
        cmd.extend(["--author", author])
    rc, out, err = _sh(cmd, end, cap=15.0)
    d = _js(out) if rc == 0 else None
    arr = d.get("data", {}).get("merge_requests") if isinstance(d, dict) and d.get("status") == "success" else None
    if rc != 0 or not isinstance(arr, list):
        return [], code + "(" + state + ")列表失败(rc=" + str(rc) + " " + _clean(err or out, 40) + ")"
    out_rows = []
    for m in arr:
        if isinstance(m, dict) and isinstance(m.get("Number"), int):
            out_rows.append(
                {
                    "repo": repo,
                    "iid": m["Number"],
                    "title": str(m.get("Title") or ""),
                    "draft": 1 if m.get("Draft") else 0,
                    "state": str(m.get("Status") or state).lower(),
                    "head_sha": str(m.get("SourceCommitId") or ""),
                    "updated_at": str(m.get("MergedAt") if state == "merged" else (m.get("UpdatedAt") or m.get("CreatedAt") or "")),
                    "source_branch": str(m.get("SourceBranch") or m.get("SourceBranchName") or ""),
                    "target_branch": str(m.get("TargetBranch") or m.get("TargetBranchName") or ""),
                    "reviewers": "",
                    "author": "",
                    "merge_status": "",
                    "approval": "",
                    "ci_summary": "unknown",
                    "unresolved_threads": 0,
                }
            )
    return out_rows, None


def _mr_status_live(row: dict[str, Any], end: float) -> dict[str, Any]:
    cmd = ["cli-tool", "ci-platform", "mr", "status", str(row["iid"]), "-R", row["repo"], "--compact", "--page-size", "100", "--json"]
    rc, out, err = _sh(cmd, end, cap=22.0)
    d = _js(out) if rc == 0 else None
    data = d.get("data") if isinstance(d, dict) and d.get("status") == "success" else None
    if rc != 0 or not isinstance(data, dict):
        return {**row, "err": "rc=" + str(rc) + " " + _clean(err, 30)}
    mrd = data.get("merge_request") or {}
    mg = data.get("mergeability") or {}
    rv = data.get("review") or {}
    ck = data.get("check_runs") or {}
    th = data.get("threads") or {}
    approved_raw = rv.get("approved_by") or []
    approved = sorted({u for u in (_uname(x) for x in (approved_raw if isinstance(approved_raw, list) else [approved_raw])) if u})
    fc = mg.get("failed_checks") or []
    mstat = "conflict" if ("checkNoConflict" in fc or mg.get("reason") == "conflict") else ("mergeable" if mg.get("mergeable") else str(mg.get("reason") or "blocked"))
    rn, fl, csum = int(ck.get("running_count") or 0), int(ck.get("failed_count") or 0), str(ck.get("summary") or "unknown")
    ci = "running/failed(" + str(fl) + ")" if rn and fl else ("running" if rn else ("some_failed(" + str(fl) + ")" if fl else csum))
    rev_raw = rv.get("reviewers")
    if not isinstance(rev_raw, list):
        rev_raw = mrd.get("reviewers")
    if not isinstance(rev_raw, list):
        rev_raw = []
    revs = sorted({u for u in (_uname(x) for x in rev_raw) if u})
    return {
        **row,
        "err": None,
        "draft": 1 if bool(mrd.get("draft", row.get("draft", 0))) else 0,
        "author": _uname(mrd.get("created_by")) or row.get("author") or "?",
        "head_sha": str(mrd.get("source_commit_id") or row.get("head_sha") or ""),
        "merge_status": mstat,
        "approval": ",".join(approved),
        "ci_summary": ci,
        "unresolved_threads": int(th.get("unresolved_count") or 0),
        "source_branch": str(mrd.get("source_branch") or mrd.get("sourceBranch") or row.get("source_branch") or ""),
        "target_branch": str(mrd.get("target_branch") or mrd.get("targetBranch") or row.get("target_branch") or ""),
        "reviewers": ",".join(revs),
    }


def _fetch_live(now_ms: int, end: float, anomalies: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    open_rows: list[dict[str, Any]] = []
    merged_rows: list[dict[str, Any]] = []
    today_start_ms = _cst_day_start_ms(now_ms)
    calls = 0
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {}
        for code, rp, sz, au in REPOS:
            futs[ex.submit(_mr_list_live, code, rp, sz, au, "open", end)] = "open"
            futs[ex.submit(_mr_list_live, code, rp, 10, au, "merged", end)] = "merged"
        status_futs = []
        for fut in cf.as_completed(futs):
            calls += 1
            kind = futs[fut]
            rows, err = fut.result()
            if err:
                anomalies.append(err)
                continue
            if kind == "merged":
                for r in rows:
                    if (_iso_ms(r["updated_at"]) or 0) >= today_start_ms:
                        merged_rows.append(r)
            else:
                for r in rows:
                    status_futs.append(ex.submit(_mr_status_live, r, end))
        for fut in cf.as_completed(status_futs):
            calls += 1
            r = fut.result()
            if r.get("err"):
                anomalies.append(str(r.get("repo")) + "!" + str(r.get("iid")) + "状态失败:" + str(r.get("err")))
            open_rows.append(r)
    return open_rows, merged_rows, calls


def _approval_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = raw
    else:
        items = str(raw or "").split(",")
    out = []
    for x in items:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return sorted(out)


def _reviewer_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = raw
    else:
        items = re.split(r"[,;]", str(raw or ""))
    out = []
    for x in items:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return sorted(out)


def _mr_state_tag(r: dict[str, Any], compact: bool = False) -> str:
    parts = []
    if r.get("conflict"):
        parts.append("冲突")
    elif r.get("mergeable"):
        parts.append("可合")
    else:
        parts.append("待批")
    appr = r.get("approved_by") or []
    if appr:
        parts.append("批:" + (appr[0] if compact else ",".join(appr[:2])))
    ci = r.get("ci_summary") or "?"
    if ci == "all_passed":
        parts.append("CI绿")
    elif ci == "some_failed":
        parts.append("CI红(" + str(r.get("ci_failed", 0)) + ")" + ("/跑" if r.get("ci_running") else ""))
    elif ci == "pending" or r.get("ci_running"):
        parts.append("CI跑" if int(r.get("ci_running") or 0) <= 1 else "CI跑(" + str(r.get("ci_running")) + ")")
    else:
        parts.append("CI:" + ci[:4])
    if r.get("unresolved_threads"):
        parts.append("未决" + str(r["unresolved_threads"]))
    res = r.get("defer_res") or {}
    if res:
        parts.append("已暂缓" if res.get("kind") in ("owner-deferred", "external-approval") else "已表态")
    elif r.get("acked"):
        parts.append("已表态")
    return "/".join(parts)


def _parse_ledger_ci(raw: str) -> tuple[str, int, int]:
    s = str(raw or "").strip()
    m = re.match(r"^running/failed\((\d+)\)$", s)
    if m:
        return "some_failed", int(m.group(1)), 1
    m = re.match(r"^some_failed\((\d+)\)$", s)
    if m:
        return "some_failed", int(m.group(1)), 0
    if s in ("running", "pending"):
        return "pending", 0, 1
    return s or "?", 0, 0


def _resolve_deferred(mr_row: dict[str, Any], items_by_mr: dict[str, list[dict[str, Any]]], now_ms: int, allow_external_approval: bool = True):
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "resolve_deferred_mr"):
        try:
            return MR_LEDGER.resolve_deferred_mr(mr_row, items_by_mr, now_ms, 8, allow_external_approval=allow_external_approval)
        except Exception:
            pass
    acked = bool(mr_row.get("acked"))
    if not acked:
        oa, hs = str(mr_row.get("owner_ack_sha") or "").strip(), str(mr_row.get("head_sha") or "").strip()
        acked = bool(oa and hs and oa == hs)
    if acked:
        return {"kind": "acked", "label": "已表态"}
    return None


def _extract_wait_mrs(item: dict[str, Any], repo_list: list[str], unique_open_iids: dict[int, str], open_iids_by_repo: dict[str, set[int]]) -> list[str]:
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "extract_wait_target_mrs"):
        try:
            return MR_LEDGER.extract_wait_target_mrs(
                item.get("title_raw") or "",
                item.get("refs") or "",
                item.get("wait_note") or "",
                repo_list,
                unique_open_iids,
                open_iids_by_repo=open_iids_by_repo,
            )
        except Exception:
            pass
    return []


def _classify_fallback_item(title: str, override: str = "", bot: str = "", repo_context: set[str] | None = None) -> tuple[str, str]:
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "_classify_item"):
        ctx = set(repo_context or ())
        try:
            return MR_LEDGER._classify_item(title, "", override, ctx, bot=bot)
        except TypeError:
            # Backward compatible with an older mr_ledger module lacking the bot parameter.
            try:
                return MR_LEDGER._classify_item(title, "", override, ctx)
            except Exception:
                pass
        except Exception:
            pass
    return "unclassified", "unclassified"


def _fallback_item_repo_context(
    title: str,
    linked: list[str],
    repo_list: list[str],
    open_repo_by_key: dict[str, str],
    *,
    refs: str = "",
    wait_note: str = "",
    comments: list[str] | None = None,
    unique_open_iids: dict[Any, str] | None = None,
    open_iids_by_repo: dict[str, set[int]] | None = None,
) -> set[str]:
    ctx: set[str] = set()
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "_kw_repos"):
        try:
            ctx |= set(MR_LEDGER._kw_repos(title or "", repo_list))
        except Exception:
            pass
    mr_keys = list(linked or [])
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "extract_item_mrs"):
        try:
            mr_keys += list(
                MR_LEDGER.extract_item_mrs(
                    title or "",
                    refs or "",
                    wait_note or "",
                    repo_list,
                    unique_open_iids=unique_open_iids or {},
                    open_iids_by_repo=open_iids_by_repo or {},
                    comments=comments or [],
                )
            )
        except Exception:
            pass
    # Explicit repository links stay valid even when the snapshot's open-MR set is stale
    # or the linked MR is already closed; reuse mr_ledger's explicit-repo parser so bare
    # numbers without a repository still never guess a repo.
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "_explicit_repos") and hasattr(MR_LEDGER, "_repo_alias_map"):
        try:
            mr_text = " ".join(
                x for x in ([title or "", refs or "", wait_note or ""] + [c or "" for c in (comments or [])]) if x
            )
            aliases = MR_LEDGER._repo_alias_map(repo_list)
            ctx |= set(MR_LEDGER._explicit_repos(mr_text, aliases))
        except Exception:
            pass
    for key in mr_keys:
        if not isinstance(key, str) or "#" not in key:
            continue
        rp = key.rsplit("#", 1)[0]
        if rp in repo_list:
            ctx.add(rp)
        elif key in open_repo_by_key:
            ctx.add(open_repo_by_key[key])
    return ctx


def _classify_fallback_mr(row: dict[str, Any]) -> tuple[str, str]:
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "_classify_mr"):
        try:
            return MR_LEDGER._classify_mr(row, {}, {})
        except Exception:
            pass
    return "unclassified", "unclassified"


def _worker_for_item(
    num: int,
    title: str,
    workers: list[dict[str, Any]],
    dispatch_refs: list[str] | None = None,
    now_ms: int | None = None,
) -> str:
    if not workers:
        return ""
    hits: list[dict[str, Any]] = []
    refs = {str(x) for x in (dispatch_refs or []) if x}
    if refs:
        for w in workers:
            if str(w.get("dispatch_id") or "") in refs:
                hits.append(w)
    if not hits:
        # Secondary compatibility path for old tasks whose Worker title carries Item<num>.
        pat = re.compile(r"(?:Item|item|#)\s*#?\s*" + str(num) + r"(?:\D|$)")
        for w in workers:
            if any(pat.search(str(w.get(k) or "")) for k in ("title", "source_title", "raw_title", "raw_source_title")):
                hits.append(w)
    if not hits:
        return ""
    parts: list[str] = []
    seen: set[str] = set()
    for w in hits[:2]:
        key = str(w.get("dispatch_id") or w.get("title") or "")
        if key in seen:
            continue
        seen.add(key)
        wt = _sanitize_human_text(w.get("title") or "进行中")
        bot = str(w.get("bot") or "?")
        age = str(w.get("age") or (_age(w.get("started_ms"), now_ms) if now_ms else "?"))
        parts.append("活跃Worker: " + wt + " (" + bot + ", 已跑" + age + ")")
    return "；".join(parts)


def _track_catalog() -> list[dict[str, str]]:
    if MR_LEDGER is not None and hasattr(MR_LEDGER, "_track_catalog"):
        try:
            cat = MR_LEDGER._track_catalog()
            if cat:
                return cat
        except Exception:
            pass
    return []


def _track_name_map() -> dict[str, str]:
    return {x["slug"]: x["name"] for x in _track_catalog()}


def _entity_key_mr(row: dict[str, Any]) -> str:
    return "mr:" + str(row.get("repo") or "") + "!" + str(row.get("iid") or row.get("num"))


def _entity_key_item(item: dict[str, Any]) -> str:
    return "item:" + str(item.get("num"))


def _entity_key_done_item(num: Any) -> str:
    return "done_item:" + str(num)


def _entity_key_merged_mr(row: dict[str, Any]) -> str:
    return "merged_mr:" + str(row.get("repo") or "") + "#" + str(row.get("iid") or row.get("num"))


def _done_entry(d: dict[str, Any]) -> dict[str, str]:
    return {
        "entity_key": _entity_key_done_item(d.get("num")),
        "entity_kind": "done_item",
        "section": "done",
        "fingerprint": "done:" + str(int(d.get("closed_at_ms") or 0)),
    }


def _merged_entry(r: dict[str, Any]) -> dict[str, str]:
    return {
        "entity_key": _entity_key_merged_mr(r),
        "entity_kind": "merged_mr",
        "section": "done",
        "fingerprint": "merged:" + str(_merged_ts_ms(r)),
    }


def _seen_shown_count(seen: dict[str, Any], key: str) -> int:
    row = seen.get(key)
    if not isinstance(row, dict):
        return 0
    try:
        return int(row.get("shown_count") or 0)
    except Exception:
        return 0


def _select_done_rows(
    done_24h: list[dict[str, Any]],
    merged_rows: list[dict[str, Any]],
    broadcast_seen: dict[str, Any],
    now_ms: int,
    allow_yesterday: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter today's merged/done rows plus one-shot unshown carryover from yesterday 21:50 CST."""
    today_start_ms = _cst_day_start_ms(now_ms)
    yesterday_2150_ms = _cst_yesterday_2150_ms(now_ms)

    def _keep(ts_ms: int, key: str) -> bool:
        if ts_ms >= today_start_ms:
            return True
        if not allow_yesterday or ts_ms < yesterday_2150_ms:
            return False
        return _seen_shown_count(broadcast_seen, key) == 0

    done_kept = [
        d for d in done_24h
        if _keep(int(d.get("closed_at_ms") or 0), _entity_key_done_item(d.get("num")))
    ]
    merged_kept = [
        r for r in merged_rows
        if _keep(_merged_ts_ms(r), _entity_key_merged_mr(r))
    ]
    return done_kept, merged_kept


def _is_torch_repo(repo: str) -> bool:
    rp = str(repo or "").rstrip("/")
    if not rp:
        return False
    if rp.rsplit("/", 1)[-1].lower() == "torch":
        return True
    for code, r, _, _ in REPOS:
        if r == rp and code == "to":
            return True
    return False


def _mr_ci_raw(r: dict[str, Any]) -> str:
    raw = r.get("ci_raw")
    if raw is None:
        raw = r.get("ci_summary")
    return str(raw or "").strip()


def _ci_failed_count(raw: str) -> int | None:
    m = re.search(r"failed\((\d+)\)", str(raw or ""), re.I)
    return int(m.group(1)) if m else None


def _mr_fingerprint(r: dict[str, Any]) -> str:
    return "|".join(
        [
            str(r.get("head_sha") or ""),
            str(r.get("state") or "open"),
            str(int(bool(r.get("draft")))),
            str(r.get("merge_status") or ""),
            str(r.get("approval") or ""),
            _mr_ci_raw(r),
            str(int(r.get("unresolved_threads") or 0)),
            str(r.get("defer_kind") or ""),
        ]
    )


def _item_fingerprint(it: dict[str, Any]) -> str:
    linked = ",".join(sorted(str(x) for x in (it.get("linked_mrs") or [])))
    return "|".join(
        [
            str(it.get("status") or ""),
            str(it.get("wait_kind") or ""),
            str(it.get("wait_until") or ""),
            str(int(it.get("latest_event_id") or 0)),
            linked,
        ]
    )


def _mr_diff(old_fp: str, row: dict[str, Any]) -> list[str]:
    old = str(old_fp or "").split("|")
    if len(old) != 8:
        return ["指纹变更"]
    oh, ost, od, om, oa, oci, ou, odef = old
    phrases: list[str] = []
    if str(row.get("head_sha") or "") != oh:
        phrases.append("新提交")
    cur_ci = _mr_ci_raw(row)
    if oci != cur_ci:
        old_l, new_l = oci.lower(), cur_ci.lower()
        old_red = ("fail" in old_l) or ("red" in old_l) or ("红" in oci)
        new_green = ("all_passed" in new_l) or ("passed" in new_l) or ("success" in new_l) or ("绿" in cur_ci)
        old_green = ("all_passed" in old_l) or ("passed" in old_l) or ("success" in old_l) or ("绿" in oci)
        new_red = ("fail" in new_l) or ("red" in new_l) or ("红" in cur_ci)
        if old_red and new_green:
            phrases.append("CI红→绿")
        elif old_green and new_red:
            phrases.append("CI绿→红")
        else:
            of, nf = _ci_failed_count(oci), _ci_failed_count(cur_ci)
            if of is not None and nf is not None and of != nf:
                phrases.append("CI失败数" + str(of) + "→" + str(nf))
            elif ("running/" in old_l) != ("running/" in new_l):
                phrases.append("CI运行态变更")
            else:
                phrases.append("CI变更")
    cur_appr = str(row.get("approval") or "")
    if oa != cur_appr:
        old_set = {x for x in oa.split(",") if x}
        new_set = {x for x in cur_appr.split(",") if x}
        added = sorted(new_set - old_set)
        removed = sorted(old_set - new_set)
        if added:
            phrases.append("新增批:" + ",".join(added))
        if removed:
            phrases.append("撤批:" + ",".join(removed))
        if not added and not removed:
            phrases.append("批准变更")
    cur_merge = str(row.get("merge_status") or "")
    if om != cur_merge:
        if om == "conflict" and cur_merge == "mergeable":
            phrases.append("冲突→可合")
        elif om == "mergeable" and cur_merge == "conflict":
            phrases.append("可合→冲突")
        else:
            phrases.append("合并状态变更")
    if ost != str(row.get("state") or "open"):
        phrases.append("状态变更")
    if od != str(int(bool(row.get("draft")))):
        phrases.append("草稿状态变更")
    if ou != str(int(row.get("unresolved_threads") or 0)):
        phrases.append("未决变更")
    if odef != str(row.get("defer_kind") or ""):
        phrases.append("暂缓状态变更")
    return phrases or ["指纹变更"]


def _item_diff(old_fp: str, item: dict[str, Any]) -> list[str]:
    old = str(old_fp or "").split("|")
    if len(old) != 5:
        return ["指纹变更"]
    ost, owk, owu, oev, olm = old
    phrases: list[str] = []
    if ost != str(item.get("status") or ""):
        phrases.append("状态变更")
    if owk != str(item.get("wait_kind") or "") or owu != str(item.get("wait_until") or ""):
        phrases.append("等待条件变更")
    if oev != str(int(item.get("latest_event_id") or 0)):
        phrases.append("新进展")
    cur_lm = ",".join(sorted(str(x) for x in (item.get("linked_mrs") or [])))
    if olm != cur_lm:
        phrases.append("关联MR变更")
    return phrases or ["指纹变更"]


def _prepare(
    data: dict[str, Any],
    items_raw: list[dict[str, Any]],
    workers: list[dict[str, Any]],
    now_ms: int,
    force_full: bool,
    anomalies: list[str],
    window_ms: int = DEFAULT_WINDOW_MS,
) -> dict[str, Any]:
    open_rows = data.get("open_rows") or []
    item_meta = data.get("item_meta") or {}
    broadcast_seen = data.get("broadcast_seen") or {}
    latest_shown_at = int(data.get("latest_shown_at") or 0)
    unique_open_iids = data.get("unique_open_iids") or {}
    open_iids_by_repo = data.get("open_iids_by_repo") or {}
    repo_list = [rp for _, rp, _, _ in REPOS]

    rows: list[dict[str, Any]] = []
    ancient: list[dict[str, Any]] = []
    for r in open_rows:
        repo = str(r.get("repo") or "")
        spec = REPO_TO_SPEC.get(repo)
        if not spec:
            continue
        code, req_author = spec
        author = str(r.get("author") or "").strip() or "?"
        if req_author and author.lower() != req_author.lower():
            continue
        iid = int(r.get("iid") or 0)
        upd_ms = _iso_ms(r.get("updated_at"))
        age_days = (now_ms - (upd_ms or now_ms)) / 86_400_000.0
        approval = ",".join(_approval_list(r.get("approval")))
        reviewers = ",".join(_reviewer_list(r.get("reviewers")))
        ci_sum, ci_fail, ci_run = _parse_ledger_ci(str(r.get("ci_summary") or ""))
        mstat = str(r.get("merge_status") or "").strip()
        head_sha = str(r.get("head_sha") or "").strip()
        ack_sha = str(r.get("owner_ack_sha") or "").strip()
        acked = bool(head_sha and ack_sha and ack_sha == head_sha)
        approved_by = _approval_list(approval)
        track = str(r.get("track") or "").strip()
        track_source = str(r.get("track_source") or "").strip()
        if not track:
            tmp = {
                **r,
                "repo": repo,
                "iid": iid,
                "author": author,
                "approval": approval,
                "source_branch": str(r.get("source_branch") or ""),
                "target_branch": str(r.get("target_branch") or ""),
            }
            track, track_source = _classify_fallback_mr(tmp)
        row = {
            "code": code,
            "repo": repo,
            "iid": iid,
            "num": iid,
            "author": author,
            "title_raw": str(r.get("title") or ""),
            "title": _sanitize_human_text(r.get("title") or ""),
            "draft": bool(r.get("draft")),
            "state": str(r.get("state") or "open").lower(),
            "head_sha": head_sha,
            "owner_ack_sha": ack_sha,
            "acked": acked,
            "decided_note": _clean(r.get("decided_note"), 32),
            "workstream": str(r.get("workstream") or ""),
            "merge_status": mstat,
            "mergeable": mstat == "mergeable",
            "conflict": mstat == "conflict",
            "approval": approval,
            "approved_by": approved_by,
            "reviewers": reviewers,
            "reviewer_list": _reviewer_list(reviewers),
            "ci_summary": ci_sum,
            "ci_raw": str(r.get("ci_summary") or ""),
            "ci_failed": ci_fail,
            "ci_running": ci_run,
            "unresolved_threads": int(r.get("unresolved_threads") or 0),
            "updated_ms": upd_ms,
            "source_branch": str(r.get("source_branch") or ""),
            "target_branch": str(r.get("target_branch") or ""),
            "track": track or "unclassified",
            "track_source": track_source or "unclassified",
            "linked_item_ids": r.get("linked_item_ids") or "[]",
            "ancient": _is_torch_repo(repo) and age_days > ANCIENT_TORCH_DAYS,
            "err": r.get("err"),
        }
        row["fingerprint"] = ""
        row["defer_res"] = None
        row["defer_kind"] = ""
        if row["ancient"]:
            ancient.append(row)
        rows.append(row)

    items: list[dict[str, Any]] = []
    items_by_mr: dict[str, list[dict[str, Any]]] = {}
    open_repo_by_key: dict[str, str] = {}
    for r in open_rows:
        rp = str(r.get("repo") or "")
        if rp:
            open_repo_by_key[rp + "#" + str(r.get("iid") or "")] = rp
    fb_open_iids_by_repo = open_iids_by_repo
    fb_unique_open_iids = unique_open_iids
    if not fb_open_iids_by_repo and open_rows:
        derived_open: dict[str, set[int]] = {}
        iid_repos: dict[int, set[str]] = {}
        for r in open_rows:
            rp = str(r.get("repo") or "")
            try:
                iid = int(r.get("iid") or 0)
            except Exception:
                continue
            if not rp or iid <= 0:
                continue
            derived_open.setdefault(rp, set()).add(iid)
            if rp in repo_list:
                iid_repos.setdefault(iid, set()).add(rp)
        fb_open_iids_by_repo = derived_open
        fb_unique_open_iids = {iid: next(iter(s)) for iid, s in iid_repos.items() if len(s) == 1}
    for it in items_raw:
        iid = int(it["num"])
        meta = item_meta.get(iid) or {}
        linked_raw = meta.get("linked_mrs")
        try:
            linked = linked_raw if isinstance(linked_raw, list) else json.loads(str(linked_raw or "[]"))
        except Exception:
            linked = []
        if not isinstance(linked, list):
            linked = []
        linked = [str(x) for x in linked if isinstance(x, str) and "#" in x]
        track = str(meta.get("track") or "").strip()
        track_source = str(meta.get("track_source") or "").strip()
        if not track:
            fb_title = str(it.get("title_raw") or meta.get("title") or "")
            fb_comments = [
                str(e.get("text") or "")
                for e in (it.get("recent_events") or [])
                if isinstance(e, dict) and e.get("text")
            ]
            fb_ctx = _fallback_item_repo_context(
                fb_title,
                linked,
                repo_list,
                open_repo_by_key,
                refs=str(it.get("refs") or ""),
                wait_note=str(it.get("wait_note") or ""),
                comments=fb_comments,
                unique_open_iids=fb_unique_open_iids,
                open_iids_by_repo=fb_open_iids_by_repo,
            )
            track, track_source = _classify_fallback_item(
                fb_title,
                str(meta.get("track_override") or ""),
                bot=str(it.get("bot") or ""),
                repo_context=fb_ctx,
            )
        wait_tag = _parse_wait_tag(it.get("wait_note") or "")
        wait_kind = str(meta.get("wait_kind") or wait_tag.get("kind") or "")
        wait_until = str(meta.get("wait_until") or wait_tag.get("until") or "")
        wait_ts = _ts_ms(meta.get("wait_ts") or it.get("wait_ts") or 0)
        raw_meta_events = meta.get("recent_events_json")
        try:
            meta_events = raw_meta_events if isinstance(raw_meta_events, list) else json.loads(str(raw_meta_events or "[]"))
        except Exception:
            meta_events = []
        if not isinstance(meta_events, list):
            meta_events = []
        fresh_events = it.get("recent_events") if isinstance(it.get("recent_events"), list) else []
        if bool(it.get("event_meta_live")):
            # Live event capture succeeded: this item's fresh snapshot is authoritative,
            # including explicit empty values after wait_note was cleared.
            recent_events = fresh_events
            wait_note_raw = str(it.get("wait_note_raw") or "").strip()
            latest_summary = str(it.get("latest_summary") or "").strip()
            latest_event_id = int(it.get("latest_event_id") or 0)
            blocker = str(it.get("blocker") or "").strip()
            next_step = str(it.get("next_step") or "").strip()
        else:
            # Only a real live capture failure falls back to the synced item_meta snapshot.
            recent_events = meta_events if meta_events else fresh_events
            wait_note_raw = str(meta.get("wait_note_raw") or "").strip()
            if not wait_note_raw:
                wait_note_raw = _strip_wait_tag(it.get("wait_note") or "")
            latest_summary = str(meta.get("latest_summary") or "").strip() or str(it.get("latest_summary") or "").strip() or wait_note_raw
            latest_event_id = int(meta.get("latest_event_id") or it.get("latest_event_id") or 0)
            blocker = str(meta.get("blocker") or it.get("blocker") or "").strip()
            next_step = str(meta.get("next_step") or it.get("next_step") or "").strip()
        if not next_step:
            next_step = _clean(wait_tag.get("reason") or "", 60)
        dispatch_refs = [str(x) for x in (it.get("dispatch_refs") or []) if x]
        latest_event_ts = _ts_ms(it.get("latest_event_ts"))
        if not latest_event_ts and recent_events:
            ev_ts = [_ts_ms(e.get("ts")) for e in recent_events if isinstance(e, dict)]
            latest_event_ts = max(ev_ts, default=0)
        item = {
            **it,
            "item_id": iid,
            "title_raw": str(it.get("title_raw") or meta.get("title") or ""),
            "track": track or "unclassified",
            "track_source": track_source or "unclassified",
            "linked_mrs": linked,
            "dispatch_refs": dispatch_refs,
            "latest_event_id": latest_event_id,
            "latest_event_ts": latest_event_ts,
            "latest_summary": latest_summary,
            "wait_note_raw": wait_note_raw,
            "recent_events": recent_events,
            "blocker": blocker,
            "next_step": next_step,
            "wait_kind": wait_kind,
            "wait_until": wait_until,
            "wait_ts": wait_ts,
            "decided_note": str(meta.get("decided_note") or ""),
            "wait_shas": meta.get("wait_shas") or "{}",
            "decided_shas": meta.get("decided_shas") or "{}",
        }
        item["since_ms"] = wait_ts if (item["status"] == "waiting" and wait_ts > 0) else int(it.get("since_ms") or now_ms)
        if item["since_ms"] and item["since_ms"] < 10**11:
            item["since_ms"] *= 1000
        item["age"] = _age(item["since_ms"], now_ms)
        item["worker_summary"] = _worker_for_item(iid, item["title_raw"], workers, dispatch_refs, now_ms)
        items.append(item)
        # wait-target MRs for silent defer gate (scoped to wait tag; plus synced wait_shas)
        wait_mrs = set(_extract_wait_mrs(item, repo_list, unique_open_iids, open_iids_by_repo))
        try:
            wshas = meta.get("wait_shas")
            if isinstance(wshas, str):
                wshas = json.loads(wshas or "{}")
            if isinstance(wshas, dict):
                wait_mrs.update(str(k) for k in wshas.keys() if isinstance(k, str) and "#" in k)
        except Exception:
            pass
        entry = {
            "item_id": iid,
            "status": item["status"],
            "wait_kind": wait_kind,
            "wait_until": wait_until,
            "wait_ts": wait_ts,
            "wait_shas": meta.get("wait_shas") or "{}",
            "decided_shas": meta.get("decided_shas") or "{}",
            "decided_note": item["decided_note"],
        }
        for key in wait_mrs:
            items_by_mr.setdefault(key, []).append(entry)

    for row in rows:
        res = _resolve_deferred(row, items_by_mr, now_ms, allow_external_approval=True)
        row["defer_res"] = res
        row["defer_kind"] = str(res.get("kind") or "") if res else ""
        row["fingerprint"] = _mr_fingerprint(row)
        key = _entity_key_mr(row)
        seen = broadcast_seen.get(key)
        if not seen:
            row["state_state"] = "new"
            row["old_fp"] = ""
            row["shown_count"] = 0
            row["diff"] = []
        else:
            old_fp = str(seen.get("last_fingerprint") or "")
            row["old_fp"] = old_fp
            row["shown_count"] = int(seen.get("shown_count") or 1)
            if old_fp == row["fingerprint"]:
                row["state_state"] = "same"
                row["diff"] = []
            else:
                row["state_state"] = "changed"
                row["diff"] = _mr_diff(old_fp, row)

    for it in items:
        it["fingerprint"] = _item_fingerprint(it)
        key = _entity_key_item(it)
        seen = broadcast_seen.get(key)
        if not seen:
            it["state_state"] = "new"
            it["old_fp"] = ""
            it["shown_count"] = 0
            it["diff"] = []
        else:
            old_fp = str(seen.get("last_fingerprint") or "")
            it["old_fp"] = old_fp
            it["shown_count"] = int(seen.get("shown_count") or 1)
            if old_fp == it["fingerprint"]:
                it["state_state"] = "same"
                it["diff"] = []
            else:
                it["state_state"] = "changed"
                it["diff"] = _item_diff(old_fp, it)
        recent_ts = _ts_ms(it.get("latest_event_ts"))
        if not recent_ts:
            ev_ts = [_ts_ms(e.get("ts")) for e in (it.get("recent_events") or []) if isinstance(e, dict)]
            recent_ts = max(ev_ts + [_ts_ms(it.get("wait_ts"))], default=0)
        it["latest_event_ts"] = recent_ts
        window_start = now_ms - max(0, int(window_ms or 0))
        it["window_changed"] = bool(
            it["state_state"] in ("new", "changed") and (not recent_ts or recent_ts >= window_start)
        )

    now_local = dt.datetime.fromtimestamp(now_ms / 1000.0, TZ)
    today_start_ms = int(now_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    full_overview = bool(force_full or latest_shown_at == 0 or latest_shown_at < today_start_ms)
    return {
        "rows": rows,
        "ancient": ancient,
        "items": items,
        "items_by_mr": items_by_mr,
        "full_overview": full_overview,
        "latest_shown_at": latest_shown_at,
        "today_start_ms": today_start_ms,
    }


def _bytes_of(lines: list[str]) -> int:
    return len(("\n".join(lines) + "\n").encode("utf-8"))


def _entry_for(row_or_item: dict[str, Any], kind: str) -> dict[str, str]:
    if kind == "mr":
        return {
            "entity_key": _entity_key_mr(row_or_item),
            "entity_kind": "mr",
            "section": str(row_or_item.get("track") or "unclassified"),
            "fingerprint": str(row_or_item.get("fingerprint") or ""),
        }
    return {
        "entity_key": _entity_key_item(row_or_item),
        "entity_kind": "item",
        "section": str(row_or_item.get("track") or "unclassified"),
        "fingerprint": str(row_or_item.get("fingerprint") or ""),
    }


def _state_icon(state: str) -> str:
    return "🆕" if state == "new" else ("🔄" if state == "changed" else "⏸")


def _short_mr_key(key: str) -> str:
    if "#" not in str(key):
        return ""
    rp, _, num = str(key).rpartition("#")
    repo_code = {rp_name: code for code, rp_name, _, _ in REPOS}
    return repo_code.get(rp, rp.rsplit("/", 1)[-1]) + "!" + num


def _linked_mr_display(item: dict[str, Any]) -> str:
    out = []
    for key in sorted(item.get("linked_mrs") or []):
        short = _short_mr_key(key)
        if short:
            out.append(short)
    return ",".join(out) if out else "无"


def _mr_link_key(row: dict[str, Any]) -> str:
    return str(row.get("repo") or "") + "#" + str(row.get("iid") or row.get("num"))


def _meaningful_target(r: dict[str, Any], lim: dict[str, int]) -> str:
    target = str(r.get("target_branch") or "").strip()
    if not target or target in ("?", "master", "main", "develop", "dev"):
        return ""
    low = target.lower()
    if low in ("nan", "none", "null") or "…" in target or low.startswith("nan/"):
        return ""
    limit = int(lim.get("target") or 24)
    if len(target.encode("utf-8")) > limit:
        return ""
    return target


def _mr_brief(r: dict[str, Any], now_ms: int) -> str:
    tag = _mr_state_tag(r, compact=True)
    revs = r.get("reviewer_list") or _reviewer_list(r.get("reviewers"))
    if revs:
        tag += "/审:" + ",".join(str(x) for x in revs[:2])
    if r.get("state_state") == "changed" and r.get("diff"):
        tag += "/变:" + "；".join(str(x) for x in r["diff"])
    icon = _state_icon(r["state_state"]) if r.get("state_state") in ("new", "changed") else ""
    return _sanitize_human_text(icon + r["code"] + "!" + str(r["iid"]) + "(" + tag + ",等" + _age(r["updated_ms"], now_ms) + ")")


_STATUS_RANK = {"needs_you": 0, "working": 1, "planned": 2, "waiting": 3}


def _build_mr_links(rows: list[dict[str, Any]], items: list[dict[str, Any]]) -> dict[str, Any]:
    """Map active Item linked_mrs to open MR rows without duplicating display.

    Each non-ancient linked MR gets one deterministic owner Item: prefer the same
    business line as the MR, then status priority, then Item number.  Secondary
    Items keep a lightweight reference to the owner; the MR entity itself stays in
    the manifest entries for every line that mentions it.
    """
    rows_by_key = {_mr_link_key(r): r for r in rows if not r.get("ancient")}
    ancient_keys = {_mr_link_key(r) for r in rows if r.get("ancient")}
    links_by_item: dict[int, list[str]] = {}
    for it in items:
        iid = int(it["num"])
        seen: list[str] = []
        for key in it.get("linked_mrs") or []:
            if isinstance(key, str) and "#" in key and key not in seen:
                seen.append(key)
        links_by_item[iid] = seen
    candidates: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        iid = int(it["num"])
        for key in links_by_item[iid]:
            if key in rows_by_key:
                candidates.setdefault(key, []).append(it)
    owner: dict[str, dict[str, Any]] = {}
    for key, its in candidates.items():
        mr_track = str(rows_by_key[key].get("track") or "")
        its_sorted = sorted(
            its,
            key=lambda it: (
                0 if str(it.get("track") or "") == mr_track else 1,
                _STATUS_RANK.get(str(it.get("status") or ""), 4),
                int(it["num"]),
            ),
        )
        owner[key] = its_sorted[0]
    owned: dict[int, list[dict[str, Any]]] = {int(it["num"]): [] for it in items}
    secondary: dict[int, list[tuple[dict[str, Any], int]]] = {int(it["num"]): [] for it in items}
    unmatched: dict[int, list[str]] = {int(it["num"]): [] for it in items}
    for it in items:
        iid = int(it["num"])
        for key in links_by_item[iid]:
            if key in owner:
                row = rows_by_key[key]
                owner_iid = int(owner[key]["num"])
                if owner_iid == iid:
                    owned[iid].append(row)
                else:
                    secondary[iid].append((row, owner_iid))
            elif key in ancient_keys:
                # Ancient torch MRs live only in the global >30d fold.
                continue
            else:
                short = _short_mr_key(key)
                if short:
                    unmatched[iid].append(short)
    for iid in owned:
        owned[iid].sort(key=lambda r: (REPO_ORDER.get(r["repo"], 99), int(r["iid"])))
        secondary[iid].sort(key=lambda pair: (REPO_ORDER.get(pair[0]["repo"], 99), int(pair[0]["iid"])))
        unmatched[iid].sort()
    return {
        "rows_by_key": rows_by_key,
        "covered_keys": set(owner.keys()),
        "owned": owned,
        "secondary": secondary,
        "unmatched": unmatched,
    }


def _item_mr_parts(
    it: dict[str, Any],
    links: dict[str, Any],
    now_ms: int,
    exclude_mr_keys: set[str] | None = None,
) -> tuple[str, str, str, list[dict[str, str]]]:
    iid = int(it["num"])
    exclude = exclude_mr_keys or set()
    owned_rows = [r for r in links["owned"].get(iid, []) if _mr_link_key(r) not in exclude]
    secondary_rows = [(r, owner_iid) for r, owner_iid in links["secondary"].get(iid, []) if _mr_link_key(r) not in exclude]
    unmatched_ids = links["unmatched"].get(iid, [])
    owned_txt = "；".join(_mr_brief(r, now_ms) for r in owned_rows)
    groups: dict[int, list[dict[str, Any]]] = {}
    for row, owner_iid in secondary_rows:
        groups.setdefault(int(owner_iid), []).append(row)
    secondary_parts: list[str] = []
    for owner_iid in sorted(groups):
        rows_for_owner = sorted(groups[owner_iid], key=lambda r: (REPO_ORDER.get(r["repo"], 99), int(r["iid"])))
        ids = [_short_mr_key(_mr_link_key(r)) for r in rows_for_owner]
        label = ",".join(ids) if len(ids) <= 2 else ids[0] + "等" + str(len(ids)) + "单"
        secondary_parts.append(label + "→见本表该MR")
    secondary_txt = "；".join(secondary_parts)
    unmatched_txt = ",".join(unmatched_ids)
    ents = [_entry_for(it, "item")]
    ents.extend(_entry_for(r, "mr") for r in owned_rows)
    ents.extend(_entry_for(r, "mr") for r, _ in secondary_rows)
    return owned_txt, secondary_txt, unmatched_txt, ents


_STATUS_CN = {"needs_you": "待决", "working": "进行中", "waiting": "等待中", "planned": "规划中", "done": "已结案", "canceled": "已取消"}


def _status_cn(st: Any) -> str:
    return _STATUS_CN.get(str(st or ""), str(st or "?"))


def _is_full_item(it: dict[str, Any]) -> bool:
    return str(it.get("status") or "") in ("working", "needs_you") or bool(it.get("window_changed"))


def _recent_event_parts(it: dict[str, Any], lim: dict[str, int]) -> list[str]:
    out: list[str] = []
    for idx, ev in enumerate((it.get("recent_events") or [])[:2], 1):
        if not isinstance(ev, dict):
            continue
        txt = _sanitize_human_text(ev.get("text") or "")
        if not txt:
            continue
        tm = str(ev.get("time") or "")
        prefix = ("[" + tm + "] ") if tm else ""
        out.append("近期" + str(idx) + ":" + _bclip(prefix + txt, lim["summary"]))
    return out


def _render_readable_item(
    it: dict[str, Any],
    lim: dict[str, int],
    *,
    owned_mr_text: str | None = None,
    secondary_mr_text: str | None = None,
    unmatched_mr_text: str | None = None,
) -> str:
    icon = _state_icon(it["state_state"])
    title = _bclip(it.get("title_raw") or "", lim["item_title"])
    status = str(it.get("status") or "")
    dur = ("已等待" if status == "waiting" else "活跃") + str(it.get("age") or "?")
    parts = ["- " + icon + " " + title, _status_cn(status), str(it.get("bot") or "?"), dur]
    if owned_mr_text is None and secondary_mr_text is None and unmatched_mr_text is None:
        linked = _linked_mr_display(it)
        owned_mr_text = linked if linked != "无" else ""
    if owned_mr_text:
        parts.append("关联MR:" + owned_mr_text)
    if secondary_mr_text:
        parts.append("另关联:" + secondary_mr_text)
    if unmatched_mr_text:
        parts.append("关联:" + unmatched_mr_text)
    worker = _sanitize_human_text(it.get("worker_summary") or "")
    if worker:
        parts.append(_bclip(worker, lim["worker"]))
    wait_note_raw = _sanitize_human_text(it.get("wait_note_raw") or "")
    if wait_note_raw:
        parts.append("等待说明:" + _bclip(wait_note_raw, lim["summary"]))
    recent = _recent_event_parts(it, lim)
    latest_summary = _sanitize_human_text(it.get("latest_summary") or "")
    if latest_summary and wait_note_raw and latest_summary != wait_note_raw:
        parts.append("摘要:" + _bclip(latest_summary, lim["summary"]))
    elif latest_summary and not wait_note_raw and not recent:
        parts.append("摘要:" + _bclip(latest_summary, lim["summary"]))
    parts.extend(recent)
    if it.get("blocker"):
        parts.append("阻塞:" + _bclip(it["blocker"], lim["blocker"]))
    if it.get("next_step"):
        parts.append("下一步:" + _bclip(it["next_step"], lim["next"]))
    if it["state_state"] == "changed" and it.get("diff"):
        parts.append("变化:" + "；".join(it["diff"]))
    if it["state_state"] == "same" and it.get("shown_count", 0) > 0:
        parts.append("(第" + str(it["shown_count"]) + "次提醒)")
    return "|".join(parts)


def _render_full_item(
    it: dict[str, Any],
    lim: dict[str, int],
    *,
    owned_mr_text: str | None = None,
    secondary_mr_text: str | None = None,
    unmatched_mr_text: str | None = None,
) -> str:
    return _render_readable_item(
        it,
        lim,
        owned_mr_text=owned_mr_text,
        secondary_mr_text=secondary_mr_text,
        unmatched_mr_text=unmatched_mr_text,
    )


def _render_full_mr(r: dict[str, Any], lim: dict[str, int]) -> str:
    icon = _state_icon(r["state_state"])
    draft = "D" if r["draft"] else "R"
    title = _bclip(r["title_raw"], lim["mr_title"])
    age = _age(r["updated_ms"], lim["_now_ms"])
    parts = ["- " + icon + " " + r["code"] + "!" + str(r["iid"]) + " " + draft + "/@" + _sanitize_human_text(r["author"])]
    target = _meaningful_target(r, lim)
    if target:
        parts.append("→" + _sanitize_human_text(target))
    parts.append(_mr_state_tag(r))
    revs = r.get("reviewer_list") or _reviewer_list(r.get("reviewers"))
    if revs:
        parts.append("审:" + _bclip(",".join(str(x) for x in revs[:2]), lim["reviewer"]))
    parts.extend(["等" + age, title])
    if r["state_state"] == "changed" and r.get("diff"):
        parts.append("变化:" + "；".join(r["diff"]))
    return " | ".join(parts)


def _render_compact_item_lines(
    items: list[dict[str, Any]],
    lim: dict[str, int],
    links: dict[str, Any] | None = None,
    now_ms: int | None = None,
    exclude_mr_keys: set[str] | None = None,
) -> list[tuple[str, list[dict[str, str]]]]:
    if not items:
        return []
    out: list[tuple[str, list[dict[str, str]]]] = []
    for it in items:
        title = _bclip(it.get("title_raw") or "", lim["item_title"])
        status = str(it.get("status") or "")
        dur = ("已等待" if status == "waiting" else "活跃") + str(it.get("age") or "?")
        parts = ["- " + _state_icon(it["state_state"]) + " " + title, _status_cn(status) + "·" + str(it.get("bot") or "?") + "·" + dur]
        note = _sanitize_human_text(it.get("wait_note_raw") or "")
        if not note:
            events = it.get("recent_events") or []
            if events and isinstance(events[0], dict):
                ev = events[0]
                tm = str(ev.get("time") or "")
                note = (("[" + tm + "] ") if tm else "") + _sanitize_human_text(ev.get("text") or "")
            else:
                note = _sanitize_human_text(it.get("latest_summary") or "")
        if note:
            parts.append(_bclip(note, lim["summary"]))
        if links is not None and now_ms is not None:
            owned_txt, secondary_txt, unmatched_txt, ents = _item_mr_parts(it, links, now_ms, exclude_mr_keys)
            if owned_txt:
                parts.append("关联MR:" + owned_txt)
            if secondary_txt:
                parts.append("另关联:" + secondary_txt)
            if unmatched_txt:
                parts.append("关联:" + unmatched_txt)
            out.append(("|".join(parts), ents))
        else:
            linked = _linked_mr_display(it)
            if linked != "无":
                parts.append(linked)
            out.append(("|".join(parts), [_entry_for(it, "item")]))
    return out


def _chunk_summary(label: str, pieces: list[tuple[str, Any]], max_line_bytes: int, max_lines: int) -> list[tuple[str, list[dict[str, str]]]]:
    total = len(pieces)
    out: list[tuple[str, list[dict[str, str]]]] = []
    idx = 0
    while idx < len(pieces) and len(out) < max_lines:
        prefix = "- " + label + "(" + str(total) + "): "
        line = prefix
        ents: list[dict[str, str]] = []
        while idx < len(pieces):
            piece, ent = pieces[idx]
            ent_list = ent if isinstance(ent, list) else [ent]
            sep = "、" if ents else ""
            cand = line + sep + piece
            if len(cand.encode("utf-8")) > max_line_bytes and ents:
                break
            if len(cand.encode("utf-8")) > max_line_bytes and not ents:
                cand = _bclip(cand, max_line_bytes)
                line = cand
                ents.extend(ent_list)
                idx += 1
                break
            line = cand
            ents.extend(ent_list)
            idx += 1
        out.append((line, ents))
    if idx < len(pieces) and out:
        last_line, last_ents = out[-1]
        for _piece, ent in pieces[idx:]:
            last_ents.extend(ent if isinstance(ent, list) else [ent])
        suffix = "等" + str(total) + "单"
        cand = last_line + suffix
        if len(cand.encode("utf-8")) <= max_line_bytes:
            out[-1] = (cand, last_ents)
        else:
            out[-1] = (last_line, last_ents)
    return out


def _render_fold_line(
    prefix: str,
    pieces: list[tuple[str, dict[str, str]]],
    max_line_bytes: int,
) -> list[tuple[str, list[dict[str, str]]]]:
    if not pieces:
        return []
    total = len(pieces)
    line = prefix
    shown = 0
    for piece, _ent in pieces:
        sep = "、" if shown else ""
        cand = line + sep + piece
        if len(cand.encode("utf-8")) > max_line_bytes and shown:
            break
        if len(cand.encode("utf-8")) > max_line_bytes and not shown:
            cand = _bclip(cand, max_line_bytes)
            line = cand
            shown += 1
            break
        line = cand
        shown += 1
    if shown < total:
        suffix = " 等" + str(total) + "条"
        if len((line + suffix).encode("utf-8")) <= max_line_bytes:
            line += suffix
    all_ents = [ent for _, ent in pieces]
    return [(line, all_ents)]


def _render_folded_mr_line(rows: list[dict[str, Any]], lim: dict[str, int]) -> list[tuple[str, list[dict[str, str]]]]:
    if not rows:
        return []
    ordered = sorted(rows, key=lambda r: (REPO_ORDER.get(r["repo"], 99), int(r["iid"])))
    pieces = [
        (r["code"] + "!" + str(r["iid"]), _entry_for(r, "mr"))
        for r in ordered
    ]
    prefix = "- 另" + str(len(ordered)) + "条暂缓MR无变化："
    return _render_fold_line(prefix, pieces, lim["summary_line_bytes"])


def _render_ancient_fold_line(rows: list[dict[str, Any]], lim: dict[str, int]) -> list[tuple[str, list[dict[str, str]]]]:
    if not rows:
        return []
    ordered = sorted(rows, key=lambda r: (REPO_ORDER.get(r["repo"], 99), int(r["iid"])))
    pieces = [
        (r["code"] + "!" + str(r["iid"]) + " " + _sanitize_human_text(r["title_raw"]), _entry_for(r, "mr"))
        for r in ordered
    ]
    prefix = "- torch>30d旧单(" + str(len(ordered)) + ")："
    return _render_fold_line(prefix, pieces, lim["summary_line_bytes"])


def _render_core_item(
    it: dict[str, Any],
    lim: dict[str, int],
    *,
    owned_mr_text: str | None = None,
    secondary_mr_text: str | None = None,
    unmatched_mr_text: str | None = None,
) -> str:
    return _render_readable_item(
        it,
        lim,
        owned_mr_text=owned_mr_text,
        secondary_mr_text=secondary_mr_text,
        unmatched_mr_text=unmatched_mr_text,
    )


def _render_core_mr(r: dict[str, Any], lim: dict[str, int]) -> str:
    icon = _state_icon(r["state_state"])
    draft = "D" if r["draft"] else "R"
    parts = ["- " + icon + " " + r["code"] + "!" + str(r["iid"]) + " " + draft + "/@" + _sanitize_human_text(r["author"])]
    target = _meaningful_target(r, lim)
    if target:
        parts.append("→" + _sanitize_human_text(target))
    parts.append(_mr_state_tag(r))
    revs = r.get("reviewer_list") or _reviewer_list(r.get("reviewers"))
    if revs:
        parts.append("审:" + _bclip(",".join(str(x) for x in revs[:2]), lim["reviewer"]))
    parts.extend(["等" + _age(r["updated_ms"], lim["_now_ms"]), _bclip(r["title_raw"], lim["mr_title"])])
    if r["state_state"] == "changed" and r.get("diff"):
        parts.append("变化:" + "；".join(r["diff"]))
    return " | ".join(parts)


def _core_limit_levels() -> list[dict[str, int]]:
    # First tier is lossless (live normal pack ~30-42KB fits under 44000B with zero truncation).
    return [
        {"item_title": 4096, "mr_title": 4096, "summary": 4096, "blocker": 4096, "next": 4096, "worker": 1024, "reviewer": 256, "target": 128, "summary_line_bytes": 30000},
        {"item_title": 512, "mr_title": 512, "summary": 1200, "blocker": 400, "next": 600, "worker": 240, "reviewer": 128, "target": 96, "summary_line_bytes": 12000},
        {"item_title": 256, "mr_title": 256, "summary": 600, "blocker": 200, "next": 300, "worker": 160, "reviewer": 96, "target": 64, "summary_line_bytes": 8000},
        {"item_title": 128, "mr_title": 128, "summary": 320, "blocker": 120, "next": 160, "worker": 120, "reviewer": 64, "target": 48, "summary_line_bytes": 5000},
    ]


def _entity_drop_priority(ctx: dict[str, Any]) -> dict[str, tuple[int, int, int, int]]:
    pm: dict[str, tuple[int, int, int, int]] = {}
    for r in ctx["rows"]:
        state_rank = 0 if r["state_state"] in ("new", "changed") else 1
        if r.get("ancient"):
            base = 7
        elif r.get("draft"):
            base = 6
        elif r.get("mergeable") and r.get("approved_by"):
            base = 2
        elif r.get("mergeable") or r.get("approved_by"):
            base = 3
        else:
            base = 4
        pm[_entity_key_mr(r)] = (state_rank, base, 1, int(r["iid"]))
    for it in ctx["items"]:
        state_rank = 0 if it["state_state"] in ("new", "changed") else 1
        base = {"needs_you": 0, "working": 1, "waiting": 4, "planned": 6}.get(it["status"], 5)
        pm[_entity_key_item(it)] = (state_rank, base, 0, int(it["num"]))
    return pm


def _drop_lowest_priority_line(
    body_lines: list[tuple[str, list[dict[str, str]]]],
    priorities: dict[str, tuple[int, int, int, int]],
) -> bool:
    best_idx = -1
    best_prio: tuple[int, int, int, int] | None = None
    for idx, (_text, ents) in enumerate(body_lines):
        if not ents:
            continue
        prio = min(priorities.get(e["entity_key"], (9, 9, 9, 0)) for e in ents)
        if best_prio is None or prio > best_prio:
            best_prio = prio
            best_idx = idx
    if best_idx < 0:
        return False
    body_lines.pop(best_idx)
    return True


def _folded_linked_mr_rows(
    items: list[dict[str, Any]],
    links: dict[str, Any],
    fold_linked_mrs: bool,
) -> tuple[list[dict[str, Any]], set[str]]:
    if not fold_linked_mrs:
        return [], set()
    rows: list[dict[str, Any]] = []
    keys: set[str] = set()
    for it in items:
        if it.get("status") != "waiting":
            continue
        for r in links["owned"].get(int(it["num"]), []):
            key = _mr_link_key(r)
            if r.get("state_state") == "same" and key not in keys:
                rows.append(r)
                keys.add(key)
    return rows, keys


def _build_core_blocks(
    ctx: dict[str, Any],
    lim: dict[str, int],
    full_overview: bool,
    retained: set[str] | None = None,
    fold_linked_mrs: bool = False,
) -> list[tuple[str, list[dict[str, str]]]]:
    rows = ctx["rows"]
    items = ctx["items"]
    links = _build_mr_links(rows, items)
    now_ms = int(lim["_now_ms"])
    catalog = _track_catalog()
    slugs = [x["slug"] for x in catalog]
    names = _track_name_map()
    for it in items:
        if it["track"] not in slugs:
            slugs.append(it["track"])
            names.setdefault(it["track"], "未归类" if it["track"] == "unclassified" else it["track"])
    for r in rows:
        if r["track"] not in slugs:
            slugs.append(r["track"])
            names.setdefault(r["track"], "未归类" if r["track"] == "unclassified" else r["track"])
    blocks: list[tuple[str, list[dict[str, str]]]] = []
    for slug in slugs:
        tr_items = [
            it for it in items
            if it["track"] == slug and (retained is None or _entity_key_item(it) in retained)
        ]
        tr_rows = [
            r for r in rows
            if r["track"] == slug
            and not r.get("ancient")
            and _mr_link_key(r) not in links["covered_keys"]
            and (retained is None or _entity_key_mr(r) in retained)
        ]
        if not tr_items and not tr_rows:
            continue
        lines: list[tuple[str, list[dict[str, str]]]] = []
        core_items: list[dict[str, Any]] = []
        compact_items: list[dict[str, Any]] = []
        for it in tr_items:
            if _is_full_item(it):
                core_items.append(it)
            else:
                compact_items.append(it)
        folded_linked, exclude_mr_keys = _folded_linked_mr_rows(tr_items, links, fold_linked_mrs)
        core_mrs: list[dict[str, Any]] = []
        fold_mrs: list[dict[str, Any]] = list(folded_linked)
        for r in tr_rows:
            if not full_overview and r["state_state"] == "same":
                fold_mrs.append(r)
            else:
                core_mrs.append(r)
        core_items.sort(key=lambda x: (0 if x["status"] == "needs_you" else (1 if x["status"] == "working" else (2 if x["status"] == "planned" else 3)), x["num"]))
        core_mrs.sort(key=lambda x: (REPO_ORDER.get(x["repo"], 99), x["iid"]))
        for it in core_items:
            owned_txt, secondary_txt, unmatched_txt, ents = _item_mr_parts(it, links, now_ms, exclude_mr_keys)
            lines.append(
                (
                    _render_core_item(
                        it,
                        lim,
                        owned_mr_text=owned_txt,
                        secondary_mr_text=secondary_txt,
                        unmatched_mr_text=unmatched_txt,
                    ),
                    ents,
                )
            )
        for r in core_mrs:
            lines.append((_render_core_mr(r, lim), [_entry_for(r, "mr")]))
        if compact_items:
            lines.extend(_render_compact_item_lines(compact_items, lim, links, now_ms, exclude_mr_keys))
        if fold_mrs:
            lines.extend(_render_folded_mr_line(fold_mrs, lim))
        if lines:
            blocks.append(("### " + names.get(slug, slug), []))
            blocks.extend(lines)
    ancient_rows = [
        r for r in rows
        if r.get("ancient") and (retained is None or _entity_key_mr(r) in retained)
    ]
    if ancient_rows:
        blocks.append(("### torch>30d旧单", []))
        blocks.extend(_render_ancient_fold_line(ancient_rows, lim))
    return blocks


def _drop_empty_headings(cand_lines: list[tuple[str, list[dict[str, str]]]]) -> list[tuple[str, list[dict[str, str]]]]:
    out: list[tuple[str, list[dict[str, str]]]] = []
    i = 0
    n = len(cand_lines)
    while i < n:
        t, e = cand_lines[i]
        if t.startswith("### "):
            j = i + 1
            while j < n and not cand_lines[j][0].startswith("#"):
                j += 1
            if j == i + 1:
                i = j
                continue
        out.append((t, e))
        i += 1
    return out


def _build_body_blocks(
    ctx: dict[str, Any],
    lim: dict[str, int],
    full_overview: bool,
    compact: bool,
    fold_linked_mrs: bool = False,
) -> list[tuple[str, list[dict[str, str]]]]:
    rows = ctx["rows"]
    items = ctx["items"]
    links = _build_mr_links(rows, items)
    now_ms = int(lim["_now_ms"])
    catalog = _track_catalog()
    slugs = [x["slug"] for x in catalog]
    names = _track_name_map()
    for it in items:
        if it["track"] not in slugs:
            slugs.append(it["track"])
            names.setdefault(it["track"], "未归类" if it["track"] == "unclassified" else it["track"])
    for r in rows:
        if r["track"] not in slugs:
            slugs.append(r["track"])
            names.setdefault(r["track"], "未归类" if r["track"] == "unclassified" else r["track"])
    blocks: list[tuple[str, list[dict[str, str]]]] = []
    for slug in slugs:
        tr_items = [it for it in items if it["track"] == slug]
        tr_rows = [
            r for r in rows
            if r["track"] == slug
            and not r.get("ancient")
            and _mr_link_key(r) not in links["covered_keys"]
        ]
        if not tr_items and not tr_rows:
            continue
        lines: list[tuple[str, list[dict[str, str]]]] = []
        full_items = []
        compact_items = []
        for it in tr_items:
            if _is_full_item(it):
                full_items.append(it)
            else:
                compact_items.append(it)
        folded_linked, exclude_mr_keys = _folded_linked_mr_rows(tr_items, links, fold_linked_mrs)
        full_mrs = []
        fold_mrs = list(folded_linked)
        for r in tr_rows:
            if compact and not full_overview and r["state_state"] == "same":
                fold_mrs.append(r)
            else:
                full_mrs.append(r)
        full_items.sort(key=lambda x: (0 if x["status"] == "needs_you" else (1 if x["status"] == "working" else (2 if x["status"] == "planned" else 3)), x["num"]))
        full_mrs.sort(key=lambda x: (REPO_ORDER.get(x["repo"], 99), x["iid"]))
        for it in full_items:
            owned_txt, secondary_txt, unmatched_txt, ents = _item_mr_parts(it, links, now_ms, exclude_mr_keys)
            lines.append(
                (
                    _render_full_item(
                        it,
                        lim,
                        owned_mr_text=owned_txt,
                        secondary_mr_text=secondary_txt,
                        unmatched_mr_text=unmatched_txt,
                    ),
                    ents,
                )
            )
        for r in full_mrs:
            lines.append((_render_full_mr(r, lim), [_entry_for(r, "mr")]))
        if compact_items:
            lines.extend(_render_compact_item_lines(compact_items, lim, links, now_ms, exclude_mr_keys))
        if fold_mrs:
            lines.extend(_render_folded_mr_line(fold_mrs, lim))
        if lines:
            heading = "### " + names.get(slug, slug)
            blocks.append((heading, []))
            blocks.extend(lines)
    ancient_rows = [r for r in rows if r.get("ancient")]
    if ancient_rows:
        blocks.append(("### torch>30d旧单", []))
        blocks.extend(_render_ancient_fold_line(ancient_rows, lim))
    return blocks

def _build_health_lines(
    ctx: dict[str, Any],
    snap: dict[str, Any],
    anomalies: list[str],
    unclassified_rows: list[dict[str, Any]],
    unclassified_items: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, str]]]]:
    lines: list[tuple[str, list[dict[str, str]]]] = [("## 健康与异常", [])]
    if snap.get("data"):
        acts = snap["data"].get("actions_taken") or []
        act_s = "；".join(_bclip(a, 48) for a in acts[:3]) if acts else "无异常"
        lines.append(("- 快照龄" + f"{snap['age_m']:.0f}" + "m: " + act_s, []))
    for r in unclassified_rows:
        lines.append(
            (
                "- 未归类: MR " + r["code"] + "!" + str(r["iid"]) + " " + _bclip(r["title_raw"], 4096),
                [_entry_for(r, "mr")],
            )
        )
    for it in unclassified_items:
        lines.append(
            (
                "- 未归类: " + _bclip(it["title_raw"], 4096),
                [_entry_for(it, "item")],
            )
        )
    if anomalies:
        lines.append(("- 采集异常: " + "；".join(_bclip(a, 54) for a in anomalies[:4]), []))
    if len(lines) == 1:
        lines.append(("- 无异常", []))
    return lines


def _build_pinned_lines(
    ctx: dict[str, Any],
    now_ms: int,
) -> tuple[list[tuple[str, list[dict[str, str]]]], dict[str, Any]]:
    items = ctx["items"]
    rows = ctx["rows"]
    needs_you = sorted([it for it in items if it["status"] == "needs_you"], key=lambda x: x["num"])
    pend_all = [
        r for r in rows
        if not r.get("err") and not r.get("ancient") and not r["draft"] and r["author"].lower() != OWNER
        and OWNER not in [u.lower() for u in r["approved_by"]]
    ]
    ready_all = [
        r for r in rows
        if not r.get("err") and not r.get("ancient") and not r["draft"] and r["author"].lower() == OWNER
        and r["mergeable"] and any(u.lower() != OWNER for u in r["approved_by"])
    ]
    folded = 0
    pinned_pend = []
    pinned_ready = []
    stale = []
    for r in pend_all:
        if r.get("defer_res"):
            folded += 1
            continue
        if r["state_state"] in ("new", "changed"):
            pinned_pend.append(r)
        else:
            stale.append(r)
    for r in ready_all:
        if r.get("defer_res"):
            folded += 1
            continue
        if r["state_state"] in ("new", "changed"):
            pinned_ready.append(r)
        else:
            stale.append(r)
    lines: list[tuple[str, list[dict[str, str]]]] = [
        ("## 置顶待Owner (待决" + str(len(needs_you)) + "｜待批" + str(len(pinned_pend)) + "｜待合" + str(len(pinned_ready)) + "｜存量" + str(len(stale)) + ")", [])
    ]
    for it in needs_you:
        icon = _state_icon(it["state_state"])
        rem = ""
        if it["state_state"] == "same":
            n = max(1, int(it.get("shown_count") or 1))
            rem = " (第" + str(n) + "次提醒)"
        body = it.get("question") or it.get("wait_note_raw") or it.get("latest_summary") or it["title_raw"]
        worker = _sanitize_human_text(it.get("worker_summary") or "")
        dur = ("已等待" if it.get("status") == "waiting" else "活跃") + str(it.get("age") or "?")
        lines.append(
            (
                "- [待决] " + icon + " " + _bclip(it["title_raw"], 4096) + " (owner:" + str(it.get("bot") or "?") + ", " + dur + ")"
                + (" " + _bclip(worker, 4096) if worker else "") + rem + " — " + _bclip(body, 4096),
                [_entry_for(it, "item")],
            )
        )
    for r in sorted(pinned_pend, key=lambda x: (REPO_ORDER.get(x["repo"], 99), x["iid"])):
        lines.append(
            (
                "- [待批] " + _state_icon(r["state_state"]) + " " + r["code"] + "!" + str(r["iid"]) + " @" + r["author"]
                + " " + _mr_state_tag(r) + " 等" + _age(r["updated_ms"], now_ms) + " " + _bclip(r["title_raw"], 4096),
                [_entry_for(r, "mr")],
            )
        )
    for r in sorted(pinned_ready, key=lambda x: (REPO_ORDER.get(x["repo"], 99), x["iid"])):
        peers = ",".join(u for u in r["approved_by"] if u.lower() != OWNER)
        lines.append(
            (
                "- [待合] " + _state_icon(r["state_state"]) + " " + r["code"] + "!" + str(r["iid"]) + " 批:@" + peers
                + " " + _mr_state_tag(r) + " 等" + _age(r["updated_ms"], now_ms) + " " + _bclip(r["title_raw"], 4096),
                [_entry_for(r, "mr")],
            )
        )
    if stale:
        total = len(stale)
        prefix = "- [存量待批未变 " + str(total) + "单] "
        line = prefix
        ents: list[dict[str, str]] = []
        for r in sorted(stale, key=lambda x: (REPO_ORDER.get(x["repo"], 99), x["iid"])):
            piece = r["code"] + "!" + str(r["iid"]) + "(@" + r["author"] + ", 等" + _age(r["updated_ms"], now_ms) + ")"
            sep = "、" if ents else ""
            cand = line + sep + piece
            if len(cand.encode("utf-8")) > 1400 and ents:
                break
            if len(cand.encode("utf-8")) > 1400 and not ents:
                cand = _bclip(cand, 1400)
                line = cand
                ents.append(_entry_for(r, "mr"))
                break
            line = cand
            ents.append(_entry_for(r, "mr"))
        if len(ents) < total:
            suffix = "等" + str(total) + "单"
            if len((line + suffix).encode("utf-8")) <= 1400:
                line += suffix
        lines.append((line, ents))
    return lines, {
        "needs_you": len(needs_you),
        "pinned_pending": len(pinned_pend),
        "pinned_ready": len(pinned_ready),
        "stale": len(stale),
        "folded": folded,
        "pinned_individual": len(needs_you) + len(pinned_pend) + len(pinned_ready),
    }


def _limit_levels() -> list[dict[str, int]]:
    return [
        {"item_title": 4096, "mr_title": 4096, "summary": 4096, "blocker": 4096, "next": 4096, "worker": 1024, "reviewer": 256, "target": 128, "summary_line_bytes": 30000},
        {"item_title": 512, "mr_title": 512, "summary": 1200, "blocker": 400, "next": 600, "worker": 240, "reviewer": 128, "target": 96, "summary_line_bytes": 12000},
        {"item_title": 256, "mr_title": 256, "summary": 600, "blocker": 200, "next": 300, "worker": 160, "reviewer": 96, "target": 64, "summary_line_bytes": 8000},
        {"item_title": 128, "mr_title": 128, "summary": 320, "blocker": 120, "next": 160, "worker": 120, "reviewer": 64, "target": 48, "summary_line_bytes": 5000},
    ]


def build_pack(
    out_path: str = DEFAULT_OUT,
    *,
    items_db: str | None = None,
    snapshot_path: str | None = None,
    ledger_db: str | None = None,
    improvement_ledger_path: str | None = None,
    force_live: bool = False,
    deadline: float = 60.0,
    manifest_path: str | None = None,
    slot: str | None = None,
    full: bool = False,
    max_bytes: int = MAX_BYTES,
    window_ms: int = DEFAULT_WINDOW_MS,
) -> dict[str, Any]:
    t0 = time.monotonic()
    end = t0 + deadline
    now_ms = int(time.time() * 1000)
    budget = int(max_bytes or MAX_BYTES)
    _TRUNC["count"] = 0
    anomalies: list[str] = []
    db_path = items_db or os.path.expanduser("~/.orca/bot-items.sqlite")
    snap_path = snapshot_path or DEFAULT_SNAP
    ldb_path = ledger_db if ledger_db is not None else DEFAULT_LEDGER_DB
    imp_path = improvement_ledger_path if improvement_ledger_path is not None else DEFAULT_IMPROVEMENT_LEDGER
    names = _bot_names()
    items_raw, done_24h = _fetch_items(db_path, now_ms, names, anomalies)
    snap = _read_snapshot(snap_path)

    cli_tool_calls = 0
    ledger_err: str | None = "force_live" if force_live else None
    data: dict[str, Any] = {"err": ledger_err}
    if not force_live:
        data = _fetch_from_ledger(ldb_path, now_ms)
        ledger_err = data.get("err")
    mr_source = "ledger"
    if ledger_err is not None:
        mr_source = "live_fallback"
        if not force_live:
            anomalies.append("MR台账降级实时抓取(" + str(ledger_err) + ")")
        open_live, merged_live, calls_live = _fetch_live(now_ms, end, anomalies)
        cli_tool_calls += calls_live
        item_meta_live = (data.get("item_meta") or {}) if isinstance(data, dict) else {}
        data = {
            "err": None,
            "open_rows": open_live,
            "merged_rows": merged_live,
            "item_meta": item_meta_live,
            "broadcast_seen": {},
            "latest_shown_at": 0,
            "ledger_age_m": 0,
            "unique_open_iids": {},
            "open_iids_by_repo": {},
        }
    if MR_LEDGER is None:
        anomalies.append("MR台账共享模块缺失(已降级:仅保留手动owner_ack过滤)")

    workers: list[dict[str, Any]] = []
    w_err = None
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        f_work = ex.submit(_fetch_workers, end, now_ms)
        workers, w_err = f_work.result()
    if w_err:
        anomalies.append(w_err)

    ctx = _prepare(data, items_raw, workers, now_ms, full, anomalies, window_ms=window_ms)
    rows = ctx["rows"]
    items = ctx["items"]
    full_overview = ctx["full_overview"]
    unclassified_rows = [r for r in rows if r["track"] == "unclassified" and not r.get("ancient")]
    unclassified_items = [it for it in items if it["track"] == "unclassified"]
    unclassified_n = len(unclassified_rows) + len(unclassified_items)

    now_local = dt.datetime.fromtimestamp(now_ms / 1000.0, TZ)
    use_slot = str(slot).strip() if slot else now_local.strftime(DELIVERY_STATE_SLOT_FMT)
    generated_at = now_local.isoformat(timespec="seconds")
    stamp = now_local.strftime("%m-%d %H:%M")
    if slot:
        try:
            stamp = dt.datetime.strptime(use_slot, DELIVERY_STATE_SLOT_FMT).strftime("%m-%d %H:%M")
        except Exception:
            pass
    aliases = "|".join(str(rp).split("/")[-1] for _, rp, _, _ in REPOS)
    if mr_source == "ledger":
        age_m = int(data.get("ledger_age_m") or 0)
        source_tag = "[源:ledger/" + str(age_m) + "m]"
    else:
        source_tag = "[源:live_fallback]"
    header_lines = [
        ("# 播报A0预采 " + stamp + " " + source_tag + " 未归类:" + str(unclassified_n), []),
        ("> MR链接: https://code.vendor.org/org-a/{" + aliases + "}/merge_requests/{n}", []),
    ]
    health_lines = _build_health_lines(ctx, snap, anomalies, unclassified_rows, unclassified_items)
    pinned_lines, pin_meta = _build_pinned_lines(ctx, now_ms)
    improve_lines: list[tuple[str, list[dict[str, str]]]] = [("## 系统治理与Utility改进台账", [])]
    for ln in _read_improvement_lines(imp_path, now_ms):
        improve_lines.append((ln, []))

    done_lines: list[tuple[str, list[dict[str, str]]]] = []
    broadcast_seen = data.get("broadcast_seen") or {}
    allow_yesterday = mr_source == "ledger" and bool(data.get("broadcast_seen_loaded"))
    done_kept, merged_kept = _select_done_rows(
        done_24h, data.get("merged_rows") or [], broadcast_seen, now_ms, allow_yesterday
    )
    if merged_kept or done_kept:
        done_lines.append(("## 今日合入与结案", []))
        if merged_kept:
            ordered_merged = sorted(merged_kept, key=_merged_ts_ms, reverse=True)
            pieces = []
            for r in ordered_merged:
                code = REPO_TO_SPEC.get(str(r.get("repo") or ""), ("?", None))[0]
                pieces.append(code + "!" + str(r.get("iid")) + " " + _bclip(r.get("title"), 4096))
            done_lines.append(("- 合入MR: " + "；".join(pieces), [_merged_entry(r) for r in ordered_merged]))
        if done_kept:
            pieces = [_bclip(d["title"], 4096) for d in done_kept]
            done_lines.append(("- 结案事项: " + "；".join(pieces), [_done_entry(d) for d in done_kept]))

    fixed_blocks = header_lines + health_lines + pinned_lines + improve_lines
    all_entity_keys = {_entity_key_mr(r) for r in rows} | {_entity_key_item(it) for it in items}
    display_by_key: dict[str, str] = {}
    for r in rows:
        display_by_key[_entity_key_mr(r)] = r["code"] + "!" + str(r["iid"])
    for it in items:
        display_by_key[_entity_key_item(it)] = _sanitize_human_text(it.get("title_raw") or "") or "事项"

    def _overflow_notice(dropped: list[str], max_bytes: int) -> str:
        if not dropped or max_bytes <= 0:
            return ""
        prefix = "- ⚠️ 预算溢出未展示" + str(len(dropped)) + "条："
        short = "- ⚠️ 预算溢出未展示" + str(len(dropped)) + "条"
        if len(prefix.encode("utf-8")) > max_bytes:
            return short if len(short.encode("utf-8")) <= max_bytes else ""
        line = prefix
        for key in dropped:
            piece = _sanitize_human_text(display_by_key.get(key, key))
            sep = "、" if line != prefix else ""
            cand = line + sep + piece
            if len(cand.encode("utf-8")) > max_bytes:
                break
            line = cand
        if line == prefix:
            line = short
        if len(line.encode("utf-8")) > max_bytes:
            return ""
        return line

    base_trunc = _TRUNC["count"]
    body_trunc = 0
    final_clipped = False
    chosen: list[tuple[str, list[dict[str, str]]]] | None = None
    for lim in _limit_levels():
        lim = dict(lim)
        lim["_now_ms"] = now_ms
        for fold_linked in (False, True):
            _TRUNC["count"] = 0
            body_blocks = _build_body_blocks(
                ctx, lim, full_overview, compact=not full_overview, fold_linked_mrs=fold_linked
            )
            cand = fixed_blocks + body_blocks + done_lines
            if _bytes_of([t for t, _ in cand]) <= budget:
                chosen = cand
                body_trunc = _TRUNC["count"]
                break
        if chosen is not None:
            break
    if chosen is None:
        # Core fallback keeps pinned + improvement ledger + today merged/done section and
        # active title/summary/next floors; unchanged/deferred MRs are folded first.
        # If dense active content still overflows, drop whole lowest-priority lines
        # and report them explicitly (never byte-clip a half sentence).
        priorities = _entity_drop_priority(ctx)
        core_levels = _core_limit_levels()
        for idx, clim in enumerate(core_levels):
            lim = dict(clim)
            lim["_now_ms"] = now_ms
            for fold_linked in (False, True):
                _TRUNC["count"] = 0
                body_blocks = _build_core_blocks(
                    ctx, lim, full_overview, None, fold_linked_mrs=fold_linked
                )
                cand = fixed_blocks + body_blocks + done_lines
                if _bytes_of([t for t, _ in cand]) <= budget:
                    chosen = cand
                    body_trunc = _TRUNC["count"]
                    break
            if chosen is not None:
                break
            if idx == len(core_levels) - 1:
                body_blocks = _drop_empty_headings(body_blocks)
                for _attempt in range(200):
                    base = fixed_blocks + body_blocks + done_lines
                    while _bytes_of([t for t, _ in base]) > budget:
                        if not _drop_lowest_priority_line(body_blocks, priorities):
                            break
                        body_blocks = _drop_empty_headings(body_blocks)
                        base = fixed_blocks + body_blocks + done_lines
                    shown_keys = {e["entity_key"] for _, ents in base for e in ents}
                    dropped_now = sorted(all_entity_keys - shown_keys)
                    if not dropped_now:
                        chosen = base
                        break
                    avail = budget - _bytes_of([t for t, _ in base]) - 1
                    notice = _overflow_notice(dropped_now, avail)
                    if notice and len((notice + "\n").encode("utf-8")) <= avail:
                        chosen = base + [(notice, [])]
                        break
                    if not _drop_lowest_priority_line(body_blocks, priorities):
                        chosen = base
                        break
                    body_blocks = _drop_empty_headings(body_blocks)
                if chosen is None:
                    chosen = fixed_blocks + body_blocks + done_lines
    if chosen is None:
        chosen = fixed_blocks + done_lines
    if _bytes_of([t for t, _ in chosen]) > budget:
        minimal = header_lines + pinned_lines + improve_lines + done_lines
        if _bytes_of([t for t, _ in minimal]) <= budget:
            chosen = minimal
    chosen = _drop_empty_headings(chosen)
    lines = [t for t, _ in chosen]
    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) > budget:
        final_clipped = True
        raw = raw[: max(0, budget - 16)].decode("utf-8", "ignore").encode("utf-8") + b"\n...(clipped)\n"
        lines = raw.decode("utf-8", "ignore").splitlines()

    entries: dict[str, dict[str, str]] = {}
    for _, ents in chosen:
        for e in ents:
            if e["entity_key"] not in entries:
                entries[e["entity_key"]] = e
    manifest_entries = sorted(entries.values(), key=lambda x: x["entity_key"])
    dropped_keys = sorted(all_entity_keys - set(entries.keys()))

    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".broadcast_pack_", suffix=".tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, out_path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise

    manifest_written = None
    if manifest_path:
        manifest = {
            "slot": use_slot,
            "generated_at": generated_at,
            "entries": manifest_entries,
        }
        mraw = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        mdir = os.path.dirname(os.path.abspath(manifest_path))
        os.makedirs(mdir, exist_ok=True)
        mfd, mtmp = tempfile.mkstemp(prefix=".broadcast_manifest_", suffix=".tmp", dir=mdir)
        try:
            with os.fdopen(mfd, "wb") as f:
                f.write(mraw)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(mtmp, 0o644)
            os.replace(mtmp, manifest_path)
        except Exception:
            if os.path.exists(mtmp):
                os.unlink(mtmp)
            raise
        manifest_written = manifest_path

    return {
        "ok": True,
        "out": out_path,
        "manifest": manifest_written,
        "source": mr_source,
        "cli_tool_calls": cli_tool_calls,
        "bytes": len(raw),
        "max_bytes": budget,
        "truncated_count": int(base_trunc + body_trunc + (1 if final_clipped else 0)),
        "window_ms": int(window_ms or 0),
        "window_changed": sum(1 for it in items if it.get("window_changed")),
        "slot": use_slot,
        "generated_at": generated_at,
        "full_overview": full_overview,
        "open_mrs": len(rows),
        "ancient_torch": len(ctx["ancient"]),
        "merged_24h": len(merged_kept),
        "merged_today": len(merged_kept),
        "done_today": len(done_kept),
        "active_items": len(items),
        "needs_you": pin_meta["needs_you"],
        "pinned_individual": pin_meta["pinned_individual"],
        "pinned_pending": pin_meta["pinned_pending"],
        "pinned_ready": pin_meta["pinned_ready"],
        "stale_pending": pin_meta["stale"],
        "folded_deferred": pin_meta["folded"],
        "unclassified": unclassified_n,
        "unclassified_mrs": len(unclassified_rows),
        "unclassified_items": len(unclassified_items),
        "entries": len(manifest_entries),
        "budget_dropped": len(dropped_keys),
        "budget_dropped_entities": dropped_keys,
        "workers": len(workers),
        "anomalies": len(anomalies),
        "elapsed_s": round(time.monotonic() - t0, 2),
    }


def _parse_window_ms(val: str) -> int:
    s = str(val or "").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", s)
    if not m:
        raise ValueError("invalid --window: " + str(val))
    mult = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}[m.group(2) or "h"]
    return int(float(m.group(1)) * mult)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="0-Token broadcast pack builder (SQLite ledger, <=44KB)")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--manifest", default=None)
    ap.add_argument("--slot", default=None)
    ap.add_argument("--items-db", default=None)
    ap.add_argument("--snapshot", default=None)
    ap.add_argument("--ledger-db", default=None)
    ap.add_argument("--improvement-ledger", default=None)
    ap.add_argument("--live", action="store_true", help="bypass shared ledger and fetch via cli-tool")
    ap.add_argument("--full", action="store_true", help="show full overview regardless of seen watermark")
    ap.add_argument("--deadline", type=float, default=60.0)
    ap.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    ap.add_argument("--window", default="2h")
    args = ap.parse_args(argv)
    try:
        res = build_pack(
            args.out,
            items_db=args.items_db,
            snapshot_path=args.snapshot,
            ledger_db=args.ledger_db,
            improvement_ledger_path=args.improvement_ledger,
            force_live=bool(args.live),
            deadline=args.deadline,
            manifest_path=args.manifest,
            slot=args.slot,
            full=bool(args.full),
            max_bytes=args.max_bytes,
            window_ms=_parse_window_ms(args.window),
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except Exception as exc:
        sys.stderr.write("ERROR: " + type(exc).__name__ + ": " + str(exc) + "\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
