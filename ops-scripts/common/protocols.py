"""Shared protocol-header SSOT (Stage2): pure stdlib, no IO/DB/subprocess/side effects.
With shared-rules on sys.path, `from common.protocols import ...` works. Only finite explicit
enums/tag syntax match, unmatched text yields None/False/diagnostics. parse_headers returns
lists (actions/scopes/waits/skills/deliveries/deps/reviews/rounds/tiers/rollover_relays),
optional escalate/bridge_state/bot_prefix, and gate_bind/anchors/invalid/deprecated.
"""
from types import MappingProxyType
import re

PROTOCOL_VERSION = "3.0.0"
ACTION_KINDS = frozenset({"A0", "A1", "A2", "A3", "A4", "A5"})
SCOPE_KINDS = frozenset({"small", "medium", "large"})
WAIT_KINDS = frozenset({"in_flight", "external_merge", "owner_paused", "external_approval", "env_window", "owner_deferred", "ci_running"})
WAIT_SUBFIELD_KEYS = frozenset({"until", "reason", "mr", "since", "to", "msg", "auto", "sla"})
SKILL_KINDS = frozenset({"serving-performance", "local-debug-helper", "metrics-guide"})
DELIVERY_KINDS = frozenset({"daily_review"})
DEP_HEADER_KINDS = frozenset({"hard", "soft"})
DEP_KIND_MAP = MappingProxyType({"hard": "blocks", "soft": "relates_to"})
DEPENDENCY_KINDS = frozenset({"hard", "soft", "none"})
DEP_KINDS = frozenset({"blocks", "relates_to"})
REVIEW_KINDS = frozenset({"L0", "L1", "L2", "L3", "design", "none"})
REVIEW_DEPRECATED_KINDS = frozenset({"auto"})
REVIEW_ROUNDS = frozenset({"R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9"})
TIER_KINDS = frozenset({"T0", "T1", "T2", "T3", "T4"})
TIER_FIELD_KEYS = frozenset({"bucket", "m", "action", "stage"})
LEGACY_BOT_ALIASES = MappingProxyType({"Utility": "Utility"})
ESCALATE_TARGETS = frozenset({"Planner", "Lead", "Utility", "惊舟", "测试员"})
BRIDGE_STATES = frozenset({"qa_closed", "item_synced", "needs_owner"})
BOT_ROUTE_TARGETS = frozenset({"Planner", "Lead", "Utility", "惊舟"})
PROJECT_KINDS = frozenset({"business", "infra", "inbox"})
MILESTONE_STATUSES = frozenset({"open", "active", "done", "canceled"})
ISSUE_STATUSES = frozenset({"open", "active", "done", "canceled"})
TICKET_STATUSES = frozenset({"working", "waiting", "needs_you", "handed_off", "closed"})
ACCEPTANCE_KINDS = frozenset({"mr_merge", "deploy_smoke", "ab_eval", "deliverable", "test_deliverable"})
REVIEW_STAGES = frozenset({"find", "verify", "slim-final", "local-light"})
TEST_ENVS = frozenset({"tester_bot", "devbox", "l20", "mlu", "local_ut"})
SMOKE_EXEMPT_REASONS = frozenset({"external_readonly_mr", "docs_only", "no_local_env"})
TRIAGE_ERROR_TYPES = frozenset({"api_error", "http_error", "network_error", "timeout", "parse_error", "diff_error", "channel_incomplete", "mixed"})
ACCEPTANCE_STATUSES = frozenset({"pending", "in_progress", "passed", "failed", "waived"})
MR_STATES = frozenset({"open", "merged", "closed"})
MR_RELATIONS = frozenset({"deliverable", "review_target", "reference"})
RUN_VERDICTS = frozenset({"running", "ok", "blocked", "paused", "error", "test_rejected"})
BROADCAST_ENTITY_TYPES = frozenset({"issue", "ticket", "mr", "acceptance"})
AUTHOR_ROLES = frozenset({"owner", "collaborator"})
SYSTEM_FROM_HANDLES = frozenset({"orca:items", "orca:background-tasks", "chat-bridge", "ci-watcher", "orca:side-chat", "cron-health-patrol", "cron-cleanup-gate", "cron-effectiveness-audit", "cron-canary-gate", "cron-daily-stage1"})
WAIT_KIND_LEGACY_ALIASES = MappingProxyType({
    "cross-bot": "in_flight", "agent-handoff": "in_flight", "bot-handoff": "in_flight", "ab-retro": "in_flight", "post-deploy-audit": "in_flight", "post-deploy-verify": "in_flight",
    "scheduled-verify": "in_flight", "shadow-observe": "in_flight", "canary-observe": "in_flight", "dev-build": "in_flight", "pilot-benchmark": "in_flight", "subchat": "in_flight",
    "ab-retro+shadow-24h": "in_flight", "ab-retro+cross-bot": "in_flight", "ci-watch": "ci_running", "ci_watch": "ci_running",
    "ci-watch+external-approval": "external_approval", "external-alignment": "external_approval", "external-reply": "external_approval", "collab-followup": "external_approval",
    "owner-decision": "owner_deferred", "owner-review": "owner_deferred", "owner-alignment": "owner_deferred", "owner-schedule": "owner_deferred", "owner-network-recovery": "owner_deferred", "gpu-host": "env_window",
})
_PLACEHOLDERS = frozenset({"*", "A*", "A3/A4", "small|medium|large"})
_KNOWN_KINDS = frozenset({"action", "scope", "wait", "skill", "delivery", "dep", "review", "round", "tier", "issue", "ticket", "project", "milestone", "rollover-relay"})
_FIELD_KEY_RE = re.compile(r"[a-z][a-z0-9_-]*")
_ISSUE_RE = re.compile(r"#?([0-9]+)")
_TICKET_RE = re.compile(r"([0-9]+)")
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_ROLLOVER_VALUE_RE = re.compile(r"from=([A-Za-z0-9_.-]+)")
_TAG_RE = re.compile(r"\[\[(ESCALATE|BRIDGE_STATE):([^\]\n]*)\]\]|(?<!\[)\[([A-Za-z][A-Za-z0-9_-]*):([^\]\n]*)\]|\[(rollover-relay)\]")
_ESCALATE_RE = re.compile(r"^\[\[ESCALATE:([^\[\]\s]+)\]\][ \t]*$")
_ESCALATE_LEGACY_RE = re.compile(r"^\[escalate:([^\[\]\s]+)\][ \t]*$", re.IGNORECASE)
_BRIDGE_STATE_RE = re.compile(r"^\[\[BRIDGE_STATE:(qa_closed|item_synced|needs_owner)(?::(\d+))?\]\][ \t]*$")
_GATE_STRICT_RE = re.compile(r"<!--\s*GATE:BIND_(START|END)\s*-->")
_GATE_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_GATE_TOKEN_RE = re.compile(r"GATE:BIND_[A-Z]+")
_BOT_ROUTE_RE = re.compile(r"^/(?P<new>bot[ \t]+)?(?P<bot>Planner|Lead|Utility|Utility|惊舟)(?:[ \t\r\n]+(?P<rest>.*))?$", re.DOTALL)


def normalize_bot_name(name):
    """Normalize legacy bot alias Utility -> Utility (primary name)."""
    if not isinstance(name, str): return name
    return LEGACY_BOT_ALIASES.get(name, name)


def _placeholder(v):
    return v in _PLACEHOLDERS or "<" in v or ">" in v or "…" in v or "..." in v


def _bad_reason(v):
    return "template_placeholder" if _placeholder(v) else "invalid_value"


def _diag(kind, value, reason):
    return {"kind": kind, "value": value, "reason": reason}


def _line_span(text, pos):
    start = max(text.rfind("\n", 0, pos), text.rfind("\r", 0, pos)) + 1
    ends = [i for i in (text.find("\n", pos), text.find("\r", pos)) if i != -1]
    return start, text[start:min(ends) if ends else len(text)]


def _line_tag(text, match, anchor, parsed):
    start, line = _line_span(text, match.start())
    token = match.group(0)
    at = line.startswith(token)
    full = at and line.rstrip(" \t") == token
    on_anchor = start == anchor
    return at, full, on_anchor, full and on_anchor and parsed is not None


def _last_nonempty_start(text):
    offset, last = 0, None
    for line in text.splitlines(keepends=True):
        if line.rstrip("\r\n").strip(): last = offset
        offset += len(line)
    return last


def _action_value(value):
    v = value.upper()
    if v in ACTION_KINDS: return v, None
    if _placeholder(value) or "+" in value or "/" in value or ".." in value: return None, "template_placeholder"
    return None, "invalid_value"


def normalize_wait_kind(raw):
    if not isinstance(raw, str): return None
    key = raw.lower()
    snake = key.replace("-", "_")
    return snake if snake in WAIT_KINDS else WAIT_KIND_LEGACY_ALIASES.get(key)


def _parse_wait(payload):
    parts = payload.split("|")
    kind = normalize_wait_kind(parts[0])
    if kind is None: return None, _bad_reason(parts[0])
    fields = {}
    for seg in parts[1:]:
        key, sep, value = seg.partition("=")
        if not sep or key not in WAIT_SUBFIELD_KEYS or not value or _placeholder(value): return None, "invalid_subfield"
        fields[key] = value
    return {"kind": kind, "raw_kind": parts[0], "is_legacy_alias": parts[0].lower() in WAIT_KIND_LEGACY_ALIASES, "fields": fields}, None


def _parse_fields(segments):
    fields = {}
    for seg in segments:
        key, sep, value = seg.partition(":")
        if not sep or not _FIELD_KEY_RE.fullmatch(key) or not value or _placeholder(value): return None, "invalid_subfield"
        if key == "round" and value not in REVIEW_ROUNDS: return None, "invalid_round"
        if key in fields: return None, "duplicate_subfield"
        fields[key] = value
    return fields, None


def _parse_review(payload):
    parts = payload.split("|")
    if parts[0] in REVIEW_DEPRECATED_KINDS: return None, "deprecated"
    if parts[0] not in REVIEW_KINDS: return None, _bad_reason(parts[0])
    fields, err = _parse_fields(parts[1:])
    return (None, err) if err else ({"kind": parts[0], "fields": fields}, None)


def _parse_round(payload):
    parts = payload.split("|")
    if parts[0] not in REVIEW_ROUNDS: return None, _bad_reason(parts[0])
    fields, err = _parse_fields(parts[1:])
    return (None, err) if err else ({"round": parts[0], "fields": fields}, None)


def _parse_tier(payload):
    parts = payload.split("|")
    if parts[0] not in TIER_KINDS: return None, _bad_reason(parts[0]), None
    fields, action = {}, None
    for seg in parts[1:]:
        key, sep, value = seg.partition(":")
        if not sep or key not in TIER_FIELD_KEYS or not value or key in fields: return None, "invalid_subfield", None
        if key == "action":
            value, err = _action_value(value)
            if err: return None, err, None
            action = value
        elif _placeholder(value): return None, "invalid_subfield", None
        fields[key] = value
    return {"level": parts[0], "fields": fields}, None, action


def _parse_dep(payload):
    parts = payload.split("|")
    if len(parts) != 2:
        reason = "template_placeholder" if len(parts) == 1 and _placeholder(parts[0]) else "invalid_format"
        return None, reason
    kind, ref = parts
    if kind not in DEP_HEADER_KINDS: return None, _bad_reason(kind)
    if not ref or _placeholder(ref) or "*" in ref or any(ch.isspace() for ch in ref): return None, _bad_reason(ref)
    return {"kind": kind, "mapped_kind": DEP_KIND_MAP[kind], "ref": ref}, None


def _parse_anchor(kind, payload):
    if kind in ("issue", "ticket"):
        match = (_ISSUE_RE if kind == "issue" else _TICKET_RE).fullmatch(payload)
        number = int(match.group(1)) if match else 0
        return (number, None) if number > 0 else (None, _bad_reason(payload))
    return (payload.lower(), None) if _SLUG_RE.fullmatch(payload) else (None, _bad_reason(payload))


def _parse_rollover_value(payload):
    if payload is None: return {"from": None}, None
    match = _ROLLOVER_VALUE_RE.fullmatch(payload)
    return ({"from": match.group(1)}, None) if match else (None, _bad_reason(payload))


def _parse_kind(kind, payload):
    if kind == "action":
        v, err = _action_value(payload)
        return (None, err) if err else ((("actions", v),), None)
    if kind == "scope":
        v = payload.lower()
        if v in SCOPE_KINDS: return ((("scopes", v),), None)
        return None, "template_placeholder" if _placeholder(payload) or "|" in payload or ".." in payload else "invalid_value"
    if kind in ("skill", "delivery"):
        field, allowed = ("skills", SKILL_KINDS) if kind == "skill" else ("deliveries", DELIVERY_KINDS)
        return (((field, payload),), None) if payload in allowed else (None, _bad_reason(payload))
    if kind == "tier":
        v, err, action = _parse_tier(payload)
        return (None, err) if err else (tuple([("tiers", v)] + ([("actions", action)] if action else [])), None)
    parsers = {"wait": _parse_wait, "dep": _parse_dep, "review": _parse_review, "round": _parse_round}
    if kind in parsers:
        v, err = parsers[kind](payload)
        return (None, err) if err else (((kind + "s", v),), None)
    if kind in ("issue", "ticket", "project", "milestone"):
        v, err = _parse_anchor(kind, payload)
        return (None, err) if err else (((kind + "_ids", v),), None)
    v, err = _parse_rollover_value(payload)
    return (None, err) if err else ((("rollover_relays", v),), None)


def _empty_headers():
    return {
        "actions": [], "scopes": [], "waits": [], "skills": [], "deliveries": [], "deps": [],
        "reviews": [], "rounds": [], "tiers": [], "rollover_relays": [], "escalate": None,
        "bridge_state": None, "bot_prefix": None,
        "gate_bind": {"status": "absent", "start_count": 0, "end_count": 0, "order_ok": True, "diagnostics": []},
        "anchors": {"issue_ids": [], "ticket_ids": [], "project_ids": [], "milestone_ids": []},
        "invalid": [], "deprecated": [],
    }


def parse_headers(text):
    out = _empty_headers()
    if not isinstance(text, str):
        out["invalid"].append(_diag("input", type(text).__name__, "not_str"))
        return out
    out["escalate"] = parse_escalate(text)
    out["bridge_state"] = parse_bridge_state(text)
    out["bot_prefix"] = parse_bot_prefix(text)
    gate = _parse_gate_bind(text)
    out["gate_bind"] = gate
    out["invalid"].extend(gate["diagnostics"])
    last_start = _last_nonempty_start(text)
    for match in _TAG_RE.finditer(text):
        dkind, dval, skind, sval, bare = match.groups()
        if bare is not None:
            kind, payload = "rollover-relay", None
            bad = (match.start() > 0 and text[match.start() - 1] == "[") or (match.end() < len(text) and text[match.end()] == "]")
        else:
            kind = dkind if dkind is not None else ("escalate" if skind.lower() == "escalate" else skind)
            if dkind is None and kind != "escalate" and kind not in _KNOWN_KINDS: continue
            payload = dval if dkind is not None else sval
            bad = "[" in payload or (kind == "rollover-relay" and match.end() < len(text) and text[match.end()] == "]")
        if bad:
            out["invalid"].append(_diag(kind, payload, "nested_tag"))
            continue
        if kind in ("ESCALATE", "escalate"):
            at, full, on, skip = _line_tag(text, match, 0, out["escalate"])
            if skip: continue
            if not at: continue
            reason = "malformed_line" if not full else "not_first_line" if not on else "template_placeholder" if _placeholder(payload) else "invalid_target"
            out["invalid"].append(_diag("escalate", payload, reason))
            continue
        if kind == "BRIDGE_STATE":
            at, full, on, skip = _line_tag(text, match, last_start, out["bridge_state"])
            if skip: continue
            if not at: continue
            reason = "malformed_line" if not full else "not_last_line" if not on else _bridge_bad_reason(payload)
            out["invalid"].append(_diag("bridge_state", payload, reason))
            continue
        entries, err = _parse_kind(kind, payload)
        if err == "deprecated": out["deprecated"].append(_diag(kind, payload, "deprecated"))
        elif err: out["invalid"].append(_diag(kind, payload, err))
        else:
            for field, value in entries:
                target = out["anchors"][field] if field.endswith("_ids") else out[field]
                if not (field.endswith("_ids") and value in target): target.append(value)
    if out["bot_prefix"] is None:
        first = (text.splitlines() or [""])[0]
        if first.startswith("/bot") and (len(first) == 4 or first[4] in " \t"):
            out["invalid"].append(_diag("bot_prefix", first[:80], "invalid_target"))
        else:
            for target in sorted(BOT_ROUTE_TARGETS | set(LEGACY_BOT_ALIASES)):
                if first.startswith("/" + target):
                    out["invalid"].append(_diag("bot_prefix", first[:80], "missing_boundary"))
                    break
    return out


def _bridge_bad_reason(payload):
    state = payload.partition(":")[0]
    if state not in BRIDGE_STATES: return "template_placeholder" if _placeholder(payload) else "invalid_state"
    return "qa_closed_with_item_id" if state == "qa_closed" else "invalid_item_id"


def _parse_gate_bind(text):
    diags, covered, seq = [], [], []
    for match in _GATE_COMMENT_RE.finditer(text):
        block = match.group(0)
        if "GATE:BIND" not in block: continue
        covered.append((match.start(), match.end()))
        strict = _GATE_STRICT_RE.fullmatch(block)
        if strict: seq.append(strict.group(1))
        else: diags.append(_diag("gate_bind", block[:80], "malformed_marker"))
    for match in _GATE_TOKEN_RE.finditer(text):
        if not any(start <= match.start() < end for start, end in covered):
            diags.append(_diag("gate_bind", match.group(0), "malformed_marker"))
    starts, ends = seq.count("START"), seq.count("END")
    malformed, order_ok, opened = bool(diags), True, False
    for kind in seq:
        if kind == "START":
            if opened:
                order_ok = False
                diags.append(_diag("gate_bind", "START", "nested_start"))
            opened = True
        else:
            if not opened:
                order_ok = False
                diags.append(_diag("gate_bind", "END", "unexpected_end"))
            opened = False
    if order_ok and starts != ends: diags.append(_diag("gate_bind", "counts", "unbalanced"))
    status = "invalid" if malformed or not order_ok else "absent" if not seq else "paired" if starts == ends else "unpaired"
    return {"status": status, "start_count": starts, "end_count": ends, "order_ok": order_ok, "diagnostics": diags}


def parse_escalate(text):
    if not isinstance(text, str): return None
    lines = text.splitlines()
    if not lines: return None
    match, legacy = _ESCALATE_RE.match(lines[0]), False
    if match is None: match, legacy = _ESCALATE_LEGACY_RE.match(lines[0]), True
    if not match: return None
    target = normalize_bot_name(match.group(1))
    return {"target": target, "is_legacy_alias": legacy} if target in ESCALATE_TARGETS else None


def parse_bridge_state(text):
    if not isinstance(text, str): return None
    lines = text.splitlines()
    while lines and not lines[-1].strip(): lines.pop()
    match = _BRIDGE_STATE_RE.match(lines[-1]) if lines else None
    if match is None: return None
    state, raw_id = match.groups()
    if state == "qa_closed": return {"state": state, "item_id": None} if raw_id is None else None
    return None if raw_id is None or int(raw_id) <= 0 else {"state": state, "item_id": int(raw_id)}


def parse_bot_prefix(text):
    if not isinstance(text, str): return None
    match = _BOT_ROUTE_RE.match(text)
    if match is None: return None
    return {"bot": normalize_bot_name(match.group("bot")), "text": (match.group("rest") or "").strip(), "is_legacy_prefix": match.group("new") is None}


def parse_rollover_relay(text):
    relays = parse_headers(text)["rollover_relays"]
    return relays[0] if relays else None


def extract_anchors(text):
    return parse_headers(text)["anchors"]


def validate_header(kind, value):
    if not isinstance(kind, str) or not isinstance(value, str): return False
    if kind == "escalate": return normalize_bot_name(value) in ESCALATE_TARGETS
    if kind == "bot_route": return normalize_bot_name(value) in BOT_ROUTE_TARGETS
    if kind == "gate_bind": return bool(_GATE_STRICT_RE.fullmatch(value))
    if any(ch in value for ch in "[]\r\n"): return False
    if kind == "bridge_state": return parse_bridge_state(f"[[BRIDGE_STATE:{value}]]") is not None
    if kind in ("rollover_relay", "rollover-relay"):
        _, err = _parse_rollover_value(value or None)
        return err is None
    if kind not in _KNOWN_KINDS: return False
    _, err = _parse_kind(kind, value)
    return err is None
