import json
import sys
import unittest
from pathlib import Path
from types import MappingProxyType

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common.protocols as P
from common.protocols import (
    PROTOCOL_VERSION, ACTION_KINDS, SCOPE_KINDS, WAIT_KINDS, WAIT_KIND_LEGACY_ALIASES,
    WAIT_SUBFIELD_KEYS, SKILL_KINDS, DELIVERY_KINDS, DEP_HEADER_KINDS, DEP_KIND_MAP,
    DEPENDENCY_KINDS, DEP_KINDS, REVIEW_KINDS, REVIEW_DEPRECATED_KINDS, REVIEW_ROUNDS,
    TIER_KINDS, TIER_FIELD_KEYS, ESCALATE_TARGETS, BRIDGE_STATES, BOT_ROUTE_TARGETS,
    PROJECT_KINDS, MILESTONE_STATUSES, ISSUE_STATUSES, TICKET_STATUSES,
    ACCEPTANCE_KINDS, ACCEPTANCE_STATUSES, MR_STATES, MR_RELATIONS, RUN_VERDICTS,
    BROADCAST_ENTITY_TYPES, AUTHOR_ROLES, SYSTEM_FROM_HANDLES,
    parse_headers, validate_header, normalize_wait_kind, extract_anchors,
    parse_escalate, parse_bridge_state, parse_bot_prefix, parse_rollover_relay,
)

EXPECTED_ALIASES = {
    "cross-bot": "in_flight", "agent-handoff": "in_flight", "bot-handoff": "in_flight",
    "ab-retro": "in_flight", "post-deploy-audit": "in_flight", "post-deploy-verify": "in_flight",
    "scheduled-verify": "in_flight", "shadow-observe": "in_flight", "canary-observe": "in_flight",
    "dev-build": "in_flight", "pilot-benchmark": "in_flight", "subchat": "in_flight",
    "ab-retro+shadow-24h": "in_flight", "ab-retro+cross-bot": "in_flight",
    "ci-watch": "ci_running", "ci_watch": "ci_running",
    "ci-watch+external-approval": "external_approval", "external-alignment": "external_approval",
    "external-reply": "external_approval", "collab-followup": "external_approval",
    "owner-decision": "owner_deferred", "owner-review": "owner_deferred",
    "owner-alignment": "owner_deferred", "owner-schedule": "owner_deferred",
    "owner-network-recovery": "owner_deferred", "gpu-host": "env_window",
}
CORPUS_PATH = Path("~/Workspace/.tmp/work_ledger_stage2/replay_corpus.json")
EMBEDDED_RAW = {
    "ev_0008": r'orca bot item add --title "[project:proj-infra][milestone:ms-stage2] work_ledger Stage 2 全通道直写" --owner Planner',
    "ev_0009": r'work_ledger ticket create --issue 101 --from Planner --to Lead --title "[ticket:201] 实现 shared-rules/common/protocols.py"',
    "ev_0010": r'orca orchestration send --type handoff --to Lead --item 101 --subject "[action:A2][scope:medium][tier:T2|bucket:G3|m:frontier-model-high] 实现 protocols.py"',
    "ev_0013": r'python3 review_launch.py start --level L2 --scope medium --round 1 --repo org-a/torch  # [review:L2][scope:medium][action:A3][round:R1] Code review (torch)',
    "ev_0016": r'orca orchestration send --type handoff --to Lead --subject "[review:L2][scope:medium][action:A4][round:R2] Verify review (torch)"',
    "ev_0020": r'work_ledger ticket update 201 --status waiting --wait-kind external-approval --wait-reason "[wait:external-approval|mr=org-a/torch#12189|since=2026-12-25T07:00:00Z]"',
    "ev_0021": r'work_ledger acceptance add --kind mr_merge --title "[issue:101] MR !12189 合入" --issue 101',
    "ev_0036": r'work_ledger ticket close 201 --latest-note "[ticket:201] MR org-a/torch#12189 merged"',
    "ev_0039": r'orca bot item add --title "[project:proj-mt] 每日 Token 效率巡检" --owner Utility',
    "ev_0053": r'orca orchestration send --type handoff --to Lead --subject "[review:L3][scope:large][action:A3][round:R1] Code review (torch)"',
    "ev_0054": r'orca orchestration send --type handoff --to Lead --subject "[review:L3][scope:large][action:A3][round:R1] Code review (torch) seat 2"',
    "ev_0057": r'python3 review_launch.py start --level L3 --scope large --round 2 --prev-pack pack-anon-r1  # [review:L3][scope:large][action:A4][round:R2] Verify review (torch)',
    "ev_0059": r'python3 review_launch.py start --level L3 --scope large --round 3 --prev-pack pack-anon-r2  # [review:L3][scope:large][action:A4][round:R3] Verify review (torch)',
    "ev_0078": r'work_ledger mr upsert --repo org-a/torch --iid 12132 --state open --title "[issue:110] 多 MR 追踪 A"',
    "ev_0079": r'work_ledger mr upsert --repo org-a/torch --iid 12189 --state open --title "[issue:110] 多 MR 追踪 B"',
    "ev_0087": r'orca orchestration send --type handoff --to Lead --item 110 --subject "[issue:110][ticket:206] 承接 MR 13855"',
    "ev_0096": r'orca orchestration send --type handoff --to Lead --subject "[issue:101][ticket:202] 冲突锚点"',
    "ev_0098": r'orca orchestration send --type handoff --to Lead --item 110 --subject "[action:A2][scope:medium] 修复 #13852"  # dedupe:delivery:msg-anon-dup-1',
    "ev_0099": r'orca orchestration send --type handoff --to Lead --item 110 --subject "[action:A2][scope:medium] 修复 #13852"  # dedupe:delivery:msg-anon-dup-1',
    "ev_0100": r'orca orchestration send --type handoff --to Lead --item 110 --subject "[action:A2][scope:medium] 修复 #13852"  # dedupe:delivery:msg-anon-dup-1',
    "ev_0104": r'orca orchestration send --type handoff --chat new --item 107 --body "[rollover-relay:from=sess-anon-a1]\n新会话先 reply --id msg-anon-rollover-1 再承接 ticket 204"',
    "ev_0108": r'orca bot item add --title "[ticket:204] 继续 work_ledger 交接"',
    "ev_0110": r'python3 review_launch.py start --level L3 --scope medium --round 1 --slim-final  # [review:L3][scope:medium][action:A4][round:R1|stage:slim-final] Verify review (torch)',
}
CORPUS_EXPECTED = {
    "ev_0008": {"anchors": {"project_ids": ["proj-infra"], "milestone_ids": ["ms-stage2"]}},
    "ev_0009": {"anchors": {"ticket_ids": [201]}},
    "ev_0010": {"actions": ["A2"], "scopes": ["medium"], "tiers": [{"level": "T2", "fields": {"bucket": "G3", "m": "frontier-model-high"}}]},
    "ev_0013": {"actions": ["A3"], "scopes": ["medium"], "reviews": [{"kind": "L2", "fields": {}}], "rounds": [{"round": "R1", "fields": {}}]},
    "ev_0016": {"actions": ["A4"], "scopes": ["medium"], "reviews": [{"kind": "L2", "fields": {}}], "rounds": [{"round": "R2", "fields": {}}]},
    "ev_0020": {"waits": [{"kind": "external_approval", "raw_kind": "external-approval", "is_legacy_alias": False, "fields": {"mr": "org-a/torch#12189", "since": "2026-12-25T07:00:00Z"}}]},
    "ev_0021": {"anchors": {"issue_ids": [101]}},
    "ev_0036": {"anchors": {"ticket_ids": [201]}},
    "ev_0039": {"anchors": {"project_ids": ["proj-mt"]}},
    "ev_0053": {"actions": ["A3"], "scopes": ["large"], "reviews": [{"kind": "L3", "fields": {}}], "rounds": [{"round": "R1", "fields": {}}]},
    "ev_0054": {"actions": ["A3"], "scopes": ["large"], "reviews": [{"kind": "L3", "fields": {}}], "rounds": [{"round": "R1", "fields": {}}]},
    "ev_0057": {"actions": ["A4"], "scopes": ["large"], "reviews": [{"kind": "L3", "fields": {}}], "rounds": [{"round": "R2", "fields": {}}]},
    "ev_0059": {"actions": ["A4"], "scopes": ["large"], "reviews": [{"kind": "L3", "fields": {}}], "rounds": [{"round": "R3", "fields": {}}]},
    "ev_0078": {"anchors": {"issue_ids": [110]}},
    "ev_0079": {"anchors": {"issue_ids": [110]}},
    "ev_0087": {"anchors": {"issue_ids": [110], "ticket_ids": [206]}},
    "ev_0096": {"anchors": {"issue_ids": [101], "ticket_ids": [202]}},
    "ev_0098": {"actions": ["A2"], "scopes": ["medium"]},
    "ev_0099": {"actions": ["A2"], "scopes": ["medium"]},
    "ev_0100": {"actions": ["A2"], "scopes": ["medium"]},
    "ev_0104": {"rollover_relays": [{"from": "sess-anon-a1"}]},
    "ev_0108": {"anchors": {"ticket_ids": [204]}},
    "ev_0110": {"actions": ["A4"], "scopes": ["medium"], "reviews": [{"kind": "L3", "fields": {}}], "rounds": [{"round": "R1", "fields": {"stage": "slim-final"}}]},
}
LINE_ANCHORED_RAW = {
    "ev_0062": r'{"hook":"chat_bridge_inbound","chat_type":"p2p","sender_role":"owner","scope":"owner_dm","text":"/bot Planner 请核对 Stage 2 排期"}',
    "ev_0063": r'orca orchestration send --type handoff --to Planner --body "[[ESCALATE:Planner]]\nItem 106 需要 Owner 决策"',
    "ev_0065": r'orca orchestration send --type status --to 惊舟 --body "已同步 Item 106\n[[BRIDGE_STATE:item_synced:106]]"',
    "ev_0067": r'{"chat_type":"group","sender_role":"non_owner_user","scope":"group_main","text":"/bot Lead 请跟进"}',
    "ev_0068": r'{"chat_type":"group","chat_id":"chat-anon-cowork","thread_id":"omt-anon-1","scope":"group_thread","text":"[[ESCALATE:Planner]] 话题跟进"}',
    "ev_0069": r'orca orchestration send --type status --to 惊舟 --body "完成\n[[BRIDGE_STATE:unknown]]"',
    "ev_0070": r'orca orchestration send --type status --to 惊舟 --body "需 Owner 拍板\n[[BRIDGE_STATE:needs_owner:106]]"',
    "ev_0104": r'orca orchestration send --type handoff --chat new --item 107 --body "[rollover-relay:from=sess-anon-a1]\n新会话先 reply --id msg-anon-rollover-1 再承接 ticket 204"',
}
DECODED_CORPUS = {
    "ev_0062": "/bot Planner 请核对 Stage 2 排期",
    "ev_0063": "[[ESCALATE:Planner]]\nItem 106 需要 Owner 决策",
    "ev_0065": "已同步 Item 106\n[[BRIDGE_STATE:item_synced:106]]",
    "ev_0067": "/bot Lead 请跟进",
    "ev_0068": "[[ESCALATE:Planner]] 话题跟进",
    "ev_0069": "完成\n[[BRIDGE_STATE:unknown]]",
    "ev_0070": "需 Owner 拍板\n[[BRIDGE_STATE:needs_owner:106]]",
    "ev_0104": "[rollover-relay:from=sess-anon-a1]\n新会话先 reply --id msg-anon-rollover-1 再承接 ticket 204",
}


def _compact(result):
    fields = ("actions", "scopes", "waits", "skills", "deliveries", "deps", "reviews",
              "rounds", "tiers", "rollover_relays", "escalate", "bridge_state", "bot_prefix",
              "deprecated", "invalid")
    out = {key: result[key] for key in fields if result[key]}
    anchors = {key: value for key, value in result["anchors"].items() if value}
    if anchors:
        out["anchors"] = anchors
    if result["gate_bind"]["status"] != "absent":
        out["gate_bind"] = result["gate_bind"]
    return out


class TestConstants(unittest.TestCase):
    def test_protocol_version_and_protocol_enums(self):
        self.assertEqual(PROTOCOL_VERSION, "3.0.0")
        self.assertEqual(ACTION_KINDS, frozenset({"A0", "A1", "A2", "A3", "A4", "A5"}))
        self.assertEqual(SCOPE_KINDS, frozenset({"small", "medium", "large"}))
        self.assertEqual(WAIT_KINDS, frozenset({"in_flight", "external_merge", "owner_paused", "external_approval", "env_window", "owner_deferred", "ci_running"}))
        self.assertEqual(WAIT_SUBFIELD_KEYS, frozenset({"until", "reason", "mr", "since", "to", "msg", "auto", "sla"}))
        self.assertEqual(SKILL_KINDS, frozenset({"serving-performance", "local-debug-helper", "metrics-guide"}))
        self.assertEqual(DELIVERY_KINDS, frozenset({"daily_review"}))
        self.assertEqual(DEP_HEADER_KINDS, frozenset({"hard", "soft"}))
        self.assertEqual(DEP_KIND_MAP, MappingProxyType({"hard": "blocks", "soft": "relates_to"}))
        self.assertEqual(DEPENDENCY_KINDS, frozenset({"hard", "soft", "none"}))
        self.assertEqual(DEP_KINDS, frozenset({"blocks", "relates_to"}))
        self.assertEqual(REVIEW_KINDS, frozenset({"L0", "L1", "L2", "L3", "design", "none"}))
        self.assertEqual(REVIEW_DEPRECATED_KINDS, frozenset({"auto"}))
        self.assertEqual(REVIEW_ROUNDS, frozenset({"R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9"}))
        self.assertEqual(TIER_KINDS, frozenset({"T0", "T1", "T2", "T3", "T4"}))
        self.assertEqual(TIER_FIELD_KEYS, frozenset({"bucket", "m", "action", "stage"}))
        self.assertEqual(ESCALATE_TARGETS, frozenset({"Planner", "Lead", "Utility", "惊舟", "测试员"}))
        self.assertEqual(BRIDGE_STATES, frozenset({"qa_closed", "item_synced", "needs_owner"}))
        self.assertEqual(BOT_ROUTE_TARGETS, frozenset({"Planner", "Lead", "Utility", "惊舟"}))
        self.assertEqual(dict(P.LEGACY_BOT_ALIASES), {"Utility": "Utility"})
        self.assertEqual(P.normalize_bot_name("Utility"), "Utility")
        self.assertEqual(P.normalize_bot_name("Utility"), "Utility")

    def test_stage2_entity_enums_exact(self):
        expected = {
            "PROJECT_KINDS": {"business", "infra", "inbox"},
            "MILESTONE_STATUSES": {"open", "active", "done", "canceled"},
            "ISSUE_STATUSES": {"open", "active", "done", "canceled"},
            "DEP_KINDS": {"blocks", "relates_to"},
            "TICKET_STATUSES": {"working", "waiting", "needs_you", "handed_off", "closed"},
            "ACCEPTANCE_KINDS": {"mr_merge", "deploy_smoke", "ab_eval", "deliverable", "test_deliverable"},
            "ACCEPTANCE_STATUSES": {"pending", "in_progress", "passed", "failed", "waived"},
            "MR_STATES": {"open", "merged", "closed"},
            "MR_RELATIONS": {"deliverable", "review_target", "reference"},
            "RUN_VERDICTS": {"running", "ok", "blocked", "paused", "error", "test_rejected"},
            "BROADCAST_ENTITY_TYPES": {"issue", "ticket", "mr", "acceptance"},
            "AUTHOR_ROLES": {"owner", "collaborator"},
            "SYSTEM_FROM_HANDLES": {"orca:items", "orca:background-tasks", "chat-bridge", "ci-watcher",
                                     "orca:side-chat", "cron-health-patrol", "cron-cleanup-gate",
                                     "cron-effectiveness-audit", "cron-canary-gate", "cron-daily-stage1"},
        }
        for name, values in expected.items():
            with self.subTest(name=name):
                actual = getattr(P, name)
                self.assertIsInstance(actual, frozenset)
                self.assertEqual(actual, frozenset(values))
        self.assertEqual(len(SYSTEM_FROM_HANDLES), 10)
        self.assertIn("orca:items", SYSTEM_FROM_HANDLES)
        self.assertNotIn("sys:orca:items", SYSTEM_FROM_HANDLES)
        self.assertTrue(WAIT_KINDS.isdisjoint(DEP_KINDS))

    def test_wait_alias_table_exact_and_immutable(self):
        self.assertIsInstance(WAIT_KIND_LEGACY_ALIASES, MappingProxyType)
        self.assertEqual(dict(WAIT_KIND_LEGACY_ALIASES), EXPECTED_ALIASES)
        self.assertEqual(len(WAIT_KIND_LEGACY_ALIASES), 26)
        for alias, target in WAIT_KIND_LEGACY_ALIASES.items():
            self.assertEqual(alias, alias.lower())
            self.assertIn(target, WAIT_KINDS)
            self.assertNotIn(alias, WAIT_KINDS)
        with self.assertRaises(TypeError):
            WAIT_KIND_LEGACY_ALIASES["cross-bot"] = "owner_deferred"
        with self.assertRaises(TypeError):
            DEP_KIND_MAP["hard"] = "relates_to"
        for name, value in vars(P).items():
            if name.isupper():
                self.assertNotIsInstance(value, (dict, list, set), name)


class TestWaitNormalize(unittest.TestCase):
    def test_canonical_snake_kebab_case_insensitive(self):
        for snake in sorted(WAIT_KINDS):
            kebab = snake.replace("_", "-")
            for raw in (snake, snake.upper(), snake.capitalize(), kebab, kebab.upper(), kebab.capitalize()):
                with self.subTest(snake=snake, raw=raw):
                    self.assertEqual(normalize_wait_kind(raw), snake)

    def test_full_alias_table_via_normalize_validate_and_parse(self):
        for alias, expected in EXPECTED_ALIASES.items():
            with self.subTest(alias=alias):
                self.assertEqual(normalize_wait_kind(alias), expected)
                self.assertEqual(normalize_wait_kind(alias.upper()), expected)
                self.assertTrue(validate_header("wait", alias))
                result = parse_headers(f"[wait:{alias}]")
                self.assertEqual(result["waits"], [{"kind": expected, "raw_kind": alias, "is_legacy_alias": True, "fields": {}}])
                self.assertEqual(result["invalid"], [])

    def test_unknown_and_free_text_never_guessed(self):
        for raw in (None, 123, "", "  ", "老板说先等等", "owner deferred", "owner_deferred ", "waiting",
                    "owner-deferred-extra", "ci_watch_extra", "gpu-host-extra", "unknown"):
            with self.subTest(raw=raw):
                self.assertIsNone(normalize_wait_kind(raw))
        free = parse_headers("老板说先等等")
        self.assertEqual(free["waits"], [])
        self.assertEqual(free["invalid"], [])
        self.assertEqual(free["deprecated"], [])
        bad = parse_headers("[wait:reason=老板说先等等]")
        self.assertEqual(bad["waits"], [])
        self.assertTrue(any(d["kind"] == "wait" and d["reason"] == "invalid_value" for d in bad["invalid"]))
        good = parse_headers("[wait:owner-deferred|reason=老板说先等等]")
        self.assertEqual(good["waits"][0]["kind"], "owner_deferred")
        self.assertEqual(good["waits"][0]["fields"], {"reason": "老板说先等等"})


class TestValidateHeader(unittest.TestCase):
    def test_positive_table(self):
        positives = [
            ("action", "A0"), ("action", "A5"), ("action", "a2"),
            ("scope", "small"), ("scope", "medium"), ("scope", "large"), ("scope", "SMALL"), ("scope", "Medium"),
            ("wait", "in_flight"), ("wait", "in-flight"), ("wait", "owner-deferred"), ("wait", "gpu-host"),
            ("wait", "owner-deferred|until=2027-01-01T00:00:00Z|reason=等 owner 确认|mr=org-a/torch#12189|since=2026-12-25T07:00:00Z|to=/path/to/file|msg=https://example.com/a?b=c|auto=true|sla=24h"),
            ("wait", "owner-deferred|reason=fix GATE:BIND_START"), ("review", "L2|stage:GATE:BIND_START"),
            ("dep", "hard|GATE:BIND_START"), ("tier", "T2|stage:GATE:BIND_START"),
            ("skill", "serving-performance"), ("skill", "local-debug-helper"), ("skill", "metrics-guide"),
            ("delivery", "daily_review"),
            ("dep", "hard|org-a/torch#123"), ("dep", "soft|issue:7"),
            ("review", "L0"), ("review", "L1"), ("review", "L2"), ("review", "L3"), ("review", "design"), ("review", "none"),
            ("review", "L2|round:R1|stage:slim-final"), ("review", "L3|round:R1|stage:2"), ("review", "none|round:R9"),
            ("round", "R1"), ("round", "R9"), ("round", "R1|stage:slim-final"),
            ("tier", "T0"), ("tier", "T4"), ("tier", "T2|bucket:G3|m:frontier-model-high"),
            ("tier", "T2|m:frontier-model-high|bucket:G3|action:a2|stage:1"),
            ("issue", "1"), ("issue", "#12"), ("ticket", "7"),
            ("project", "proj-mt"), ("project", "Proj_MT"), ("project", "a"),
            ("milestone", "ms-stage2"), ("milestone", "MS-1"),
            ("escalate", "Planner"), ("escalate", "Lead"), ("escalate", "Utility"), ("escalate", "惊舟"), ("escalate", "测试员"),
            ("bot_route", "Planner"), ("bot_route", "Lead"), ("bot_route", "Utility"), ("bot_route", "惊舟"),
            ("bridge_state", "qa_closed"), ("bridge_state", "item_synced:106"), ("bridge_state", "needs_owner:1"),
            ("rollover_relay", ""), ("rollover_relay", "from=a4636a1f"), ("rollover_relay", "from=sess-anon-a1"),
            ("rollover-relay", "from=A.b_c-1"),
            ("gate_bind", "<!-- GATE:BIND_START -->"), ("gate_bind", "<!--GATE:BIND_END-->"),
        ]
        for kind, value in positives:
            with self.subTest(kind=kind, value=value):
                self.assertTrue(validate_header(kind, value))
        for key in WAIT_SUBFIELD_KEYS:
            self.assertTrue(validate_header("wait", f"owner-deferred|{key}=value with spaces"))

    def test_negative_table(self):
        negatives = [
            ("action", "A6"), ("action", "*"), ("action", "A*"), ("action", "A3/A4"), ("action", "A2+A3/A4"),
            ("action", "A1|A3"), ("action", "A1..A5"), ("action", ""), ("action", "A2 "),
            ("scope", "*"), ("scope", "small|medium|large"), ("scope", "small|medium"), ("scope", "..."),
            ("scope", "tiny"), ("scope", "small "), ("scope", "<scope>"),
            ("wait", "*"), ("wait", "..."), ("wait", "<kind>"), ("wait", "老板说先等等"),
            ("wait", "owner deferred"), ("wait", "owner_deferred "), ("wait", "owner-deferred|reason="),
            ("wait", "owner-deferred|unknown=x"), ("wait", "owner-deferred|noequals"),
            ("wait", "owner-deferred|reason=..."), ("wait", "owner-deferred|reason=<x>"),
            ("wait", "owner-deferred|until=..."),
            ("skill", "*"), ("skill", "<name>"), ("skill", "serving_performance"), ("skill", "serving-performance-extra"), ("skill", ""),
            ("delivery", "*"), ("delivery", "daily-review"), ("delivery", "daily_review_extra"), ("delivery", ""),
            ("dep", "*"), ("dep", "..."), ("dep", "hard|<ref>"), ("dep", "hard|"), ("dep", "soft|a b"),
            ("dep", "hard|a*b"), ("dep", "none|ref"), ("dep", "hard|a|b"), ("dep", "HARD|ref"),
            ("review", "auto"), ("review", "AUTO"), ("review", "*"), ("review", "Lx"), ("review", "L1|L2|L3"),
            ("review", "none|design"), ("review", "L2|round:R10"), ("review", "L2|round:R0"),
            ("review", "L2|round:"), ("review", "L2|stage:..."), ("review", "L2|round:R1|round:R2"),
            ("review", "L2|foo"), ("review", "L2|Stage:x"),
            ("round", "*"), ("round", "R0"), ("round", "R10"), ("round", "R2+"), ("round", "R1|round:R10"),
            ("round", "R1|stage:..."), ("round", "R1|bad"), ("round", ""),
            ("tier", "..."), ("tier", "*"), ("tier", "T5"), ("tier", "t2"), ("tier", "T2|model:fast-model"),
            ("tier", "T2|effort:medium"), ("tier", "T2|bucket:G4-A|model:fast-model|effort:medium"),
            ("tier", "T2|action:A3/A4"), ("tier", "T2|action:*"), ("tier", "T2|bucket:..."),
            ("tier", "T2|bucket:G3|bucket:G4"), ("tier", "T2|bucket"), ("tier", "T2|m:frontier-model-high|bad"),
            ("issue", "0"), ("issue", "#0"), ("issue", "-1"), ("issue", "#-1"), ("issue", "abc"),
            ("issue", "*"), ("issue", "<id>"), ("issue", "#"), ("issue", "+1"), ("issue", "1.5"),
            ("ticket", "0"), ("ticket", "-1"), ("ticket", "abc"), ("ticket", "*"), ("ticket", "#1"), ("ticket", "<id>"),
            ("project", "*"), ("project", "<id>"), ("project", "-bad"), ("project", "_bad"), ("project", ""),
            ("project", "a b"), ("project", "proj.mt"),
            ("milestone", "*"), ("milestone", "<id>"), ("milestone", "-bad"), ("milestone", "a b"),
            ("escalate", "Coder"), ("escalate", "<目标Bot>"), ("escalate", "<Bot>"), ("escalate", "..."),
            ("escalate", ""), ("escalate", "Plannerx"), ("escalate", "Planner "),
            ("bot_route", "Coder"), ("bot_route", "<name>"), ("bot_route", "..."), ("bot_route", ""), ("bot_route", "Planner长"),
            ("bridge_state", "unknown"), ("bridge_state", "..."), ("bridge_state", "qa_closed:1"),
            ("bridge_state", "qa_closed:0"), ("bridge_state", "item_synced"), ("bridge_state", "item_synced:0"),
            ("bridge_state", "item_synced:abc"), ("bridge_state", "needs_owner"), ("bridge_state", "needs_owner:0"),
            ("bridge_state", "needs_owner:-1"), ("bridge_state", "needs_owner:<id>"), ("bridge_state", ""),
            ("rollover_relay", "from=<sid8>"), ("rollover_relay", "from="), ("rollover_relay", "from=a b"),
            ("rollover_relay", "from=@bad"), ("rollover_relay", "from=a/b"), ("rollover_relay", "from=a?b"),
            ("rollover_relay", "foo"), ("rollover_relay", "..."), ("rollover_relay", "from=@669,672），Item 510 符号保留（_is_owner_direct_prompt@823、ORCA_BOT_ITEMS_DB@860、[needs-you-guard"),
            ("gate_bind", "GATE:BIND_START"), ("gate_bind", "<!-- GATE:BIND_START extra -->"),
            ("gate_bind", "<!-- GATE:BIND_START -->x"), ("gate_bind", "<!-- GATE:BIND -->"),
            ("gate_bind", "<!-- GATE:BIND_START"), ("unknown", "x"),
        ]
        for kind, value in negatives:
            with self.subTest(kind=kind, value=value):
                self.assertFalse(validate_header(kind, value))
        for kind, value in ((None, "x"), ("action", None), ("action", 123), ("review", "auto")):
            self.assertFalse(validate_header(kind, value))

    def test_deprecated_review_auto_is_not_valid_level(self):
        result = parse_headers("[review:auto]")
        self.assertEqual(result["reviews"], [])
        self.assertEqual(result["invalid"], [])
        self.assertEqual(result["deprecated"], [{"kind": "review", "value": "auto", "reason": "deprecated"}])
        self.assertFalse(validate_header("review", "auto"))


class TestParseHeaders(unittest.TestCase):
    def test_all_header_kinds_structured_extraction(self):
        text = ("[action:a2][scope:MEDIUM]"
                "[wait:cross-bot|until=2027-01-01T00:00:00Z|reason=等 owner 确认|mr=org-a/torch#12189|since=2026-12-25T07:00:00Z|to=/path/to/file|msg=hello world|auto=true|sla=24h]"
                "[skill:serving-performance][delivery:daily_review][dep:hard|org-a/torch#123]"
                "[review:L2|round:R1|stage:slim-final][round:R1|stage:slim-final]"
                "[tier:T2|action:a3|bucket:G3|m:frontier-model-high][project:Proj-MT][milestone:MS-1][issue:#12][ticket:7]"
                "[rollover-relay:from=a4636a1f]")
        result = parse_headers(text)
        self.assertEqual(result["actions"], ["A2", "A3"])
        self.assertEqual(result["scopes"], ["medium"])
        self.assertEqual(result["waits"], [{
            "kind": "in_flight", "raw_kind": "cross-bot", "is_legacy_alias": True,
            "fields": {"until": "2027-01-01T00:00:00Z", "reason": "等 owner 确认",
                       "mr": "org-a/torch#12189", "since": "2026-12-25T07:00:00Z",
                       "to": "/path/to/file", "msg": "hello world", "auto": "true", "sla": "24h"},
        }])
        self.assertEqual(result["skills"], ["serving-performance"])
        self.assertEqual(result["deliveries"], ["daily_review"])
        self.assertEqual(result["deps"], [{"kind": "hard", "mapped_kind": "blocks", "ref": "org-a/torch#123"}])
        self.assertEqual(result["reviews"], [{"kind": "L2", "fields": {"round": "R1", "stage": "slim-final"}}])
        self.assertEqual(result["rounds"], [{"round": "R1", "fields": {"stage": "slim-final"}}])
        self.assertEqual(result["tiers"], [{"level": "T2", "fields": {"action": "A3", "bucket": "G3", "m": "frontier-model-high"}}])
        self.assertEqual(result["anchors"], {"issue_ids": [12], "ticket_ids": [7], "project_ids": ["proj-mt"], "milestone_ids": ["ms-1"]})
        self.assertEqual(result["rollover_relays"], [{"from": "a4636a1f"}])
        self.assertIsNone(result["escalate"]); self.assertIsNone(result["bridge_state"]); self.assertIsNone(result["bot_prefix"])
        self.assertEqual(result["gate_bind"], {"status": "absent", "start_count": 0, "end_count": 0, "order_ok": True, "diagnostics": []})
        self.assertEqual(result["invalid"], []); self.assertEqual(result["deprecated"], [])

    def test_tier_key_order_and_all_tier_levels(self):
        for level in sorted(TIER_KINDS):
            with self.subTest(level=level):
                result = parse_headers(f"[tier:{level}|m:frontier-model-high|bucket:G3|stage:1|action:a2]")
                self.assertEqual(result["tiers"], [{"level": level, "fields": {"m": "frontier-model-high", "bucket": "G3", "stage": "1", "action": "A2"}}])
                self.assertEqual(result["actions"], ["A2"])
                self.assertEqual(result["invalid"], [])

    def test_wait_each_subfield_key_preserved(self):
        values = {"until": "2027-01-01T00:00:00Z", "reason": "等 owner 确认", "mr": "org-a/torch#12189",
                  "since": "2026-12-25T07:00:00Z", "to": "/path/to/file", "msg": "https://example.com/a?b=c",
                  "auto": "true", "sla": "24h"}
        for key, value in values.items():
            with self.subTest(key=key):
                result = parse_headers(f"[wait:owner-deferred|{key}={value}]")
                self.assertEqual(result["waits"][0]["kind"], "owner_deferred")
                self.assertEqual(result["waits"][0]["fields"], {key: value})
                self.assertEqual(result["invalid"], [])

    def test_invalid_and_deprecated_diagnostics(self):
        bad = [
            ("[action:*]", "action", "template_placeholder"), ("[action:A*]", "action", "template_placeholder"),
            ("[action:]", "action", "invalid_value"),
            ("[action:A3/A4]", "action", "template_placeholder"), ("[action:A1..A5]", "action", "template_placeholder"),
            ("[scope:*]", "scope", "template_placeholder"), ("[scope:small|medium|large]", "scope", "template_placeholder"),
            ("[scope:...]", "scope", "template_placeholder"), ("[skill:*]", "skill", "template_placeholder"),
            ("[skill:<name>]", "skill", "template_placeholder"), ("[delivery:*]", "delivery", "template_placeholder"),
            ("[dep:*]", "dep", "template_placeholder"), ("[dep:hard|<ref>]", "dep", "template_placeholder"),
            ("[wait:*]", "wait", "template_placeholder"), ("[wait:...]", "wait", "template_placeholder"),
            ("[wait:<kind>]", "wait", "template_placeholder"), ("[wait:owner-deferred|reason=...]", "wait", "invalid_subfield"),
            ("[wait:owner-deferred|bad]", "wait", "invalid_subfield"), ("[wait:owner-deferred|unknown=x]", "wait", "invalid_subfield"),
            ("[review:*]", "review", "template_placeholder"), ("[review:L1|L2|L3]", "review", "invalid_subfield"),
            ("[review:none|design]", "review", "invalid_subfield"), ("[review:Lx]", "review", "invalid_value"),
            ("[review:L2|round:R10]", "review", "invalid_round"), ("[round:R2+]", "round", "invalid_value"),
            ("[round:*]", "round", "template_placeholder"), ("[round:R10]", "round", "invalid_value"),
            ("[tier:...]", "tier", "template_placeholder"), ("[tier:T2|action:A3/A4]", "tier", "template_placeholder"),
            ("[tier:T2|bucket:...]", "tier", "invalid_subfield"), ("[tier:T2|model:fast-model]", "tier", "invalid_subfield"),
            ("[issue:0]", "issue", "invalid_value"), ("[issue:-1]", "issue", "invalid_value"),
            ("[issue:abc]", "issue", "invalid_value"), ("[issue:*]", "issue", "template_placeholder"),
            ("[ticket:0]", "ticket", "invalid_value"), ("[ticket:-1]", "ticket", "invalid_value"),
            ("[ticket:abc]", "ticket", "invalid_value"), ("[ticket:*]", "ticket", "template_placeholder"),
            ("[project:*]", "project", "template_placeholder"), ("[project:-bad]", "project", "invalid_value"),
            ("[milestone:<id>]", "milestone", "template_placeholder"),
            ("[rollover-relay:from=<sid8>]", "rollover-relay", "template_placeholder"),
            ("[rollover-relay:from=@669,672），Item 510 符号保留（_is_owner_direct_prompt@823、ORCA_BOT_ITEMS_DB@860、[needs-you-guard]", "rollover-relay", "nested_tag"),
        ]
        for text, kind, reason in bad:
            with self.subTest(text=text):
                result = parse_headers(text)
                self.assertTrue(any(d["kind"] == kind and d["reason"] == reason for d in result["invalid"]), result["invalid"])
        for field in ("actions", "scopes", "waits", "skills", "deliveries", "deps", "reviews", "rounds", "tiers", "rollover_relays"):
            self.assertEqual(parse_headers("[action:*][scope:*][wait:*][skill:*][delivery:*][dep:*][review:*][round:*][tier:*][rollover-relay:from=<sid8>]")[field], [])
        auto = parse_headers("[review:auto]")
        self.assertEqual(auto["deprecated"], [{"kind": "review", "value": "auto", "reason": "deprecated"}])
        self.assertEqual(auto["invalid"], [])

    def test_nested_and_continuous_tag_boundaries(self):
        continuous = parse_headers("[action:A2][scope:small][issue:1][ticket:2][project:P][milestone:M][action:A3][issue:#1][ticket:2]")
        self.assertEqual(continuous["actions"], ["A2", "A3"])
        self.assertEqual(continuous["scopes"], ["small"])
        self.assertEqual(continuous["anchors"], {"issue_ids": [1], "ticket_ids": [2], "project_ids": ["p"], "milestone_ids": ["m"]})
        self.assertEqual(continuous["invalid"], [])
        ignored = parse_headers("see [issue](https://example.com) and [review](https://example.com)\nx = d[action] + cfg[scope] + row[tier] + state[wait]")
        self.assertEqual(ignored["invalid"], [])
        self.assertEqual(ignored["anchors"], {"issue_ids": [], "ticket_ids": [], "project_ids": [], "milestone_ids": []})
        self.assertEqual([ignored[key] for key in ("actions", "scopes", "waits", "reviews", "tiers")], [[], [], [], [], []])
        nested_wait = parse_headers("[wait:owner-deferred|reason=see [issue:7]]")
        self.assertEqual(nested_wait["waits"], [])
        self.assertEqual(nested_wait["anchors"]["issue_ids"], [])
        self.assertTrue(any(d["kind"] == "wait" and d["reason"] == "nested_tag" for d in nested_wait["invalid"]))
        nested_action = parse_headers("[action:A2[scope:small]]")
        self.assertEqual(nested_action["actions"], [])
        self.assertEqual(nested_action["scopes"], [])
        self.assertTrue(any(d["kind"] == "action" and d["reason"] == "nested_tag" for d in nested_action["invalid"]))
        unknown_then_known = parse_headers("[x][issue:7]")
        self.assertEqual(unknown_then_known["anchors"]["issue_ids"], [7])
        self.assertEqual(unknown_then_known["invalid"], [])
        self.assertIsNone(parse_headers("[[escalate:Planner]]")["escalate"])
        self.assertIsNone(parse_headers("[[escalate:Planner]]")["bot_prefix"])
        self.assertEqual(parse_headers("[ESCALATE:Planner]")["escalate"], {"target": "Planner", "is_legacy_alias": True})
        self.assertEqual(parse_headers("[[ESCALATE:Planner]]")["escalate"], {"target": "Planner", "is_legacy_alias": False})
        self.assertEqual(parse_headers("note [[ESCALATE:Planner]] here")["invalid"], [])

    def test_gate_bind_pairing_diagnostics(self):
        cases = [
            ("", "absent", 0, 0, True, []),
            ("plain text", "absent", 0, 0, True, []),
            ("<!-- GATE:BIND_START -->\nbody\n<!-- GATE:BIND_END -->", "paired", 1, 1, True, []),
            ("<!--\tGATE:BIND_START\t-->\n<!--GATE:BIND_END-->", "paired", 1, 1, True, []),
            ("<!-- GATE:BIND_START -->\n<!-- GATE:BIND_END -->\n<!-- GATE:BIND_START -->\n<!-- GATE:BIND_END -->", "paired", 2, 2, True, []),
            ("<!-- GATE:BIND_START -->\nbody", "unpaired", 1, 0, True, ["unbalanced"]),
            ("<!-- GATE:BIND_START -->\n<!-- GATE:BIND_END -->\n<!-- GATE:BIND_START -->", "unpaired", 2, 1, True, ["unbalanced"]),
            ("<!-- GATE:BIND_END -->", "invalid", 0, 1, False, ["unexpected_end"]),
            ("<!-- GATE:BIND_END -->\n<!-- GATE:BIND_START -->", "invalid", 1, 1, False, ["unexpected_end"]),
            ("<!-- GATE:BIND_START -->\n<!-- GATE:BIND_START -->\n<!-- GATE:BIND_END -->", "invalid", 2, 1, False, ["nested_start"]),
            ("<!-- GATE:BIND_START -->\n<!-- GATE:BIND_END -->\n<!-- GATE:BIND_END -->", "invalid", 1, 2, False, ["unexpected_end"]),
            ("<!-- GATE:BIND_START extra -->", "invalid", 0, 0, True, ["malformed_marker"]),
            ("GATE:BIND_START", "invalid", 0, 0, True, ["malformed_marker"]),
            ("<!-- GATE:BIND_START -->\n<!-- GATE:BIND_END -->\nGATE:BIND_END", "invalid", 1, 1, True, ["malformed_marker"]),
        ]
        for text, status, starts, ends, order_ok, reasons in cases:
            with self.subTest(text=text):
                result = parse_headers(text)
                gate = result["gate_bind"]
                self.assertEqual(gate["status"], status)
                self.assertEqual((gate["start_count"], gate["end_count"]), (starts, ends))
                self.assertEqual(gate["order_ok"], order_ok)
                self.assertEqual([d["reason"] for d in gate["diagnostics"]], reasons)
                self.assertEqual([d for d in result["invalid"] if d["kind"] == "gate_bind"], gate["diagnostics"])

    def test_escalate_anchored_and_invalid_diagnostics(self):
        valid = parse_headers("[[ESCALATE:Planner]]\nItem 106")
        self.assertEqual(valid["escalate"], {"target": "Planner", "is_legacy_alias": False})
        self.assertEqual(valid["invalid"], [])
        for text, legacy in (("[ESCALATE:Planner]\nbody", True), ("[escalate:Lead]\nbody", True), ("[EsCaLaTe:Utility]", True)):
            result = parse_headers(text)
            self.assertEqual(result["escalate"]["is_legacy_alias"], legacy)
            self.assertEqual(result["invalid"], [])
        cases = [
            ("body\n[[ESCALATE:Planner]]", "not_first_line", "Planner"),
            ("\n[[ESCALATE:Planner]]", "not_first_line", "Planner"),
            ("[[ESCALATE:Coder]]", "invalid_target", "Coder"),
            ("[[ESCALATE:<目标Bot>]]", "template_placeholder", "<目标Bot>"),
            ("[[ESCALATE:...]]", "template_placeholder", "..."),
            ("[[ESCALATE:Planner]] 话题跟进", "malformed_line", "Planner"),
            ("[ESCALATE:Planner] extra", "malformed_line", "Planner"),
        ]
        for text, reason, value in cases:
            with self.subTest(text=text):
                result = parse_headers(text)
                self.assertIsNone(result["escalate"])
                self.assertTrue(any(d["kind"] == "escalate" and d["reason"] == reason and d["value"] == value for d in result["invalid"]), result["invalid"])
        for text in (" [[ESCALATE:Planner]]", "note [[ESCALATE:Planner]] here", "[[escalate:Planner]]"):
            result = parse_headers(text)
            self.assertIsNone(result["escalate"])
            self.assertEqual(result["invalid"], [])

    def test_bridge_state_anchored_and_invalid_diagnostics(self):
        valid = parse_headers("答复\n[[BRIDGE_STATE:qa_closed]]\n\n  \n")
        self.assertEqual(valid["bridge_state"], {"state": "qa_closed", "item_id": None})
        self.assertEqual(valid["invalid"], [])
        valid2 = parse_headers("答复\n[[BRIDGE_STATE:item_synced:106]]")
        self.assertEqual(valid2["bridge_state"], {"state": "item_synced", "item_id": 106})
        self.assertEqual(valid2["invalid"], [])
        cases = [
            ("[[BRIDGE_STATE:qa_closed]]\n尾部", "not_last_line", "qa_closed"),
            ("[[BRIDGE_STATE:unknown]]", "invalid_state", "unknown"),
            ("[[BRIDGE_STATE:qa_closed:1]]", "qa_closed_with_item_id", "qa_closed:1"),
            ("[[BRIDGE_STATE:item_synced]]", "invalid_item_id", "item_synced"),
            ("[[BRIDGE_STATE:item_synced:0]]", "invalid_item_id", "item_synced:0"),
            ("[[BRIDGE_STATE:needs_owner:abc]]", "invalid_item_id", "needs_owner:abc"),
            ("[[BRIDGE_STATE:...]]", "template_placeholder", "..."),
            ("[[BRIDGE_STATE:qa_closed]] extra", "malformed_line", "qa_closed"),
        ]
        for text, reason, value in cases:
            with self.subTest(text=text):
                result = parse_headers(text)
                self.assertIsNone(result["bridge_state"])
                self.assertTrue(any(d["kind"] == "bridge_state" and d["reason"] == reason and d["value"] == value for d in result["invalid"]), result["invalid"])
        for text in ("答复 [[BRIDGE_STATE:qa_closed]]", "答复\n  [[BRIDGE_STATE:qa_closed]]"):
            result = parse_headers(text)
            self.assertIsNone(result["bridge_state"])
            self.assertEqual(result["invalid"], [])
        duplicate = parse_headers("答复\n[[BRIDGE_STATE:qa_closed]]\n[[BRIDGE_STATE:item_synced:1]]")
        self.assertEqual(duplicate["bridge_state"], {"state": "item_synced", "item_id": 1})
        self.assertTrue(any(d["reason"] == "not_last_line" and d["value"] == "qa_closed" for d in duplicate["invalid"]))

    def test_bot_prefix_and_rollover_in_parse_headers(self):
        bot = parse_headers("/bot Planner 请核对 Stage 2 排期")
        self.assertEqual(bot["bot_prefix"], {"bot": "Planner", "text": "请核对 Stage 2 排期", "is_legacy_prefix": False})
        self.assertEqual(bot["invalid"], [])
        bad_bot = parse_headers("/bot <name> hi")
        self.assertIsNone(bad_bot["bot_prefix"])
        self.assertTrue(any(d["kind"] == "bot_prefix" and d["reason"] == "invalid_target" for d in bad_bot["invalid"]))
        bad_old = parse_headers("/Planner你好")
        self.assertIsNone(bad_old["bot_prefix"])
        self.assertTrue(any(d["kind"] == "bot_prefix" and d["reason"] == "missing_boundary" for d in bad_old["invalid"]))
        rollover = parse_headers("[rollover-relay]\n[rollover-relay:from=sess-anon-a1]")
        self.assertEqual(rollover["rollover_relays"], [{"from": None}, {"from": "sess-anon-a1"}])
        self.assertEqual(rollover["invalid"], [])

    def test_non_str_empty_and_never_raises(self):
        for value in (None, 123, [], {}, b"bytes"):
            result = parse_headers(value)
            self.assertEqual(result["invalid"], [{"kind": "input", "value": type(value).__name__, "reason": "not_str"}])
            self.assertEqual(result["actions"], [])
            self.assertEqual(result["anchors"], {"issue_ids": [], "ticket_ids": [], "project_ids": [], "milestone_ids": []})
        for text in ("", "[]", "[[", "]]", "[[[]]]", "[action:", "[action:A2", "[wait:]", "[tier:T2|]",
                     "[review:auto]", "\x00", "老板说先等等", "[[ESCALATE:]]", "[[BRIDGE_STATE:]]"):
            with self.subTest(text=text):
                result = parse_headers(text)
                self.assertIsInstance(result, dict)
        for func in (parse_escalate, parse_bridge_state, parse_bot_prefix, parse_rollover_relay, extract_anchors):
            for value in (None, 123, [], b"bytes"):
                with self.subTest(func=func.__name__, value=value):
                    func(value)


class TestLineParsers(unittest.TestCase):
    def test_parse_escalate(self):
        valid = {
            "[[ESCALATE:Planner]]": {"target": "Planner", "is_legacy_alias": False},
            "[[ESCALATE:Lead]]  \t": {"target": "Lead", "is_legacy_alias": False},
            "[[ESCALATE:Utility]]\nbody": {"target": "Utility", "is_legacy_alias": False},
            "[[ESCALATE:Utility]]\nbody": {"target": "Utility", "is_legacy_alias": False},
            "[[ESCALATE:惊舟]]": {"target": "惊舟", "is_legacy_alias": False},
            "[[ESCALATE:测试员]]": {"target": "测试员", "is_legacy_alias": False},
            "[ESCALATE:Planner]": {"target": "Planner", "is_legacy_alias": True},
            "[escalate:Planner]": {"target": "Planner", "is_legacy_alias": True},
            "[EsCaLaTe:Lead]\nbody": {"target": "Lead", "is_legacy_alias": True},
        }
        for text, expected in valid.items():
            with self.subTest(text=text):
                self.assertEqual(parse_escalate(text), expected)
        invalid = ["", "plain", " [[ESCALATE:Planner]]", "\n[[ESCALATE:Planner]]", "prefix [[ESCALATE:Planner]]",
                   "body\n[[ESCALATE:Planner]]", "[[ESCALATE:Planner]] extra", "[[ESCALATE:Planner]] 话题跟进",
                   "[[ESCALATE:Coder]]", "[[ESCALATE:<目标Bot>]]", "[[ESCALATE:<Bot>]]", "[[ESCALATE:...]]",
                   "[[ESCALATE:]]", "[[escalate:Planner]]", "[ESCALATE:Planner] extra", "[escalate:Planner]]"]
        for text in invalid:
            with self.subTest(text=text):
                self.assertIsNone(parse_escalate(text))

    def test_parse_bridge_state(self):
        valid = {
            "[[BRIDGE_STATE:qa_closed]]": {"state": "qa_closed", "item_id": None},
            "答复\n[[BRIDGE_STATE:qa_closed]]": {"state": "qa_closed", "item_id": None},
            "答复\n[[BRIDGE_STATE:qa_closed]]\n\n  \n\t\n": {"state": "qa_closed", "item_id": None},
            "[[BRIDGE_STATE:item_synced:106]]": {"state": "item_synced", "item_id": 106},
            "答复\n[[BRIDGE_STATE:needs_owner:7]]  \t": {"state": "needs_owner", "item_id": 7},
            "\n[[BRIDGE_STATE:item_synced:1]]": {"state": "item_synced", "item_id": 1},
        }
        for text, expected in valid.items():
            with self.subTest(text=text):
                self.assertEqual(parse_bridge_state(text), expected)
        invalid = ["", "plain", "[[BRIDGE_STATE:unknown]]", "[[BRIDGE_STATE:...]]",
                   "[[BRIDGE_STATE:qa_closed:1]]", "[[BRIDGE_STATE:qa_closed:0]]",
                   "[[BRIDGE_STATE:item_synced]]", "[[BRIDGE_STATE:item_synced:0]]",
                   "[[BRIDGE_STATE:item_synced:abc]]", "[[BRIDGE_STATE:needs_owner]]",
                   "[[BRIDGE_STATE:needs_owner:0]]", "[[BRIDGE_STATE:needs_owner:-1]]",
                   "答复\n[[BRIDGE_STATE:qa_closed]]\n尾部", "答复 [[BRIDGE_STATE:qa_closed]]",
                   "答复\n  [[BRIDGE_STATE:qa_closed]]", "[[BRIDGE_STATE:qa_closed]] extra"]
        for text in invalid:
            with self.subTest(text=text):
                self.assertIsNone(parse_bridge_state(text))

    def test_parse_bot_prefix(self):
        valid = {
            "/bot Planner 请核对 Stage 2 排期": {"bot": "Planner", "text": "请核对 Stage 2 排期", "is_legacy_prefix": False},
            "/bot Lead 请跟进": {"bot": "Lead", "text": "请跟进", "is_legacy_prefix": False},
            "/bot Utility": {"bot": "Utility", "text": "", "is_legacy_prefix": False},
            "/bot Utility": {"bot": "Utility", "text": "", "is_legacy_prefix": False},
            "/bot 惊舟\n第二行": {"bot": "惊舟", "text": "第二行", "is_legacy_prefix": False},
            "/bot\tPlanner\thi": {"bot": "Planner", "text": "hi", "is_legacy_prefix": False},
            "/Planner 请核对": {"bot": "Planner", "text": "请核对", "is_legacy_prefix": True},
            "/Lead": {"bot": "Lead", "text": "", "is_legacy_prefix": True},
            "/Utility\n第二行": {"bot": "Utility", "text": "第二行", "is_legacy_prefix": True},
            "/Utility\n第二行": {"bot": "Utility", "text": "第二行", "is_legacy_prefix": True},
            "/惊舟  hello  ": {"bot": "惊舟", "text": "hello", "is_legacy_prefix": True},
        }
        for text, expected in valid.items():
            with self.subTest(text=text):
                self.assertEqual(parse_bot_prefix(text), expected)
        invalid = ["", "plain", "/bot", "/bot Planner你好", "/bot Planner长 hi", "/botPlanner hi",
                   "/Planner长 hi", "/Planner你好", "/Planner/Lead hi", "/Planner/Lead", "/Planner，你好",
                   "/Coder hi", "/bot <name> hi", " /Planner hi", "\n/Planner hi", "hello\n/bot Planner hi"]
        for text in invalid:
            with self.subTest(text=text):
                self.assertIsNone(parse_bot_prefix(text))

    def test_parse_rollover_relay(self):
        valid = {
            "[rollover-relay]": {"from": None},
            "body\n[rollover-relay]\nmore": {"from": None},
            "[rollover-relay:from=a4636a1f]": {"from": "a4636a1f"},
            "[rollover-relay:from=sess-anon-a1]": {"from": "sess-anon-a1"},
            "prefix [rollover-relay:from=52bec299] suffix": {"from": "52bec299"},
            "[rollover-relay:from=A.b_c-1]": {"from": "A.b_c-1"},
            "[rollover-relay][action:A2]": {"from": None},
        }
        for text, expected in valid.items():
            with self.subTest(text=text):
                self.assertEqual(parse_rollover_relay(text), expected)
        invalid = ["", "plain", "[rollover-relay:from=<sid8>]", "[rollover-relay:from=]",
                   "[rollover-relay:from=@669,672），Item 510 符号保留（_is_owner_direct_prompt@823、ORCA_BOT_ITEMS_DB@860、[needs-you-guard]",
                   "[rollover-relay:from=a b]", "[rollover-relay:from=a/b]", "[rollover-relay:foo]",
                   "[[rollover-relay]]", "[x[rollover-relay]]", "[rollover-relay:from=a4636a1f"]
        for text in invalid:
            with self.subTest(text=text):
                self.assertIsNone(parse_rollover_relay(text))
        for text in ("[x[rollover-relay]]", "[rollover-relay]]", "[wait:owner-deferred|reason=[rollover-relay:from=abc] suffix]"):
            with self.subTest(text=text):
                self.assertEqual(parse_headers(text)["rollover_relays"], [])
                self.assertIsNone(parse_rollover_relay(text))
        nested = parse_headers("[wait:owner-deferred|reason=[rollover-relay:from=abc] suffix]")
        self.assertTrue(any(d["kind"] == "wait" and d["reason"] == "nested_tag" for d in nested["invalid"]))

    def test_extract_anchors_order_and_dedupe(self):
        text = ("[issue:1][issue:#1][ticket:2][ticket:2][project:Proj-MT][project:proj-mt]"
                "[milestone:MS-1][milestone:ms-1][issue:3][ticket:1][issue:1]")
        self.assertEqual(extract_anchors(text), {"issue_ids": [1, 3], "ticket_ids": [2, 1], "project_ids": ["proj-mt"], "milestone_ids": ["ms-1"]})
        self.assertEqual(extract_anchors("[issue:0][issue:-1][issue:abc][ticket:*][project:*]"),
                         {"issue_ids": [], "ticket_ids": [], "project_ids": [], "milestone_ids": []})
        for value in (None, 123, [], {}):
            self.assertEqual(extract_anchors(value), {"issue_ids": [], "ticket_ids": [], "project_ids": [], "milestone_ids": []})


class TestCorpusSamples(unittest.TestCase):
    def test_embedded_real_corpus_raw_samples(self):
        self.assertEqual(len(EMBEDDED_RAW), 23)
        for event_id, raw in EMBEDDED_RAW.items():
            with self.subTest(event_id=event_id):
                self.assertEqual(_compact(parse_headers(raw)), CORPUS_EXPECTED[event_id])
                self.assertEqual(parse_headers(raw)["invalid"], [])
                self.assertEqual(parse_headers(raw)["deprecated"], [])

    def test_decoded_line_anchored_corpus_samples(self):
        expected = {
            "ev_0062": {"bot_prefix": {"bot": "Planner", "text": "请核对 Stage 2 排期", "is_legacy_prefix": False}},
            "ev_0063": {"escalate": {"target": "Planner", "is_legacy_alias": False}},
            "ev_0065": {"bridge_state": {"state": "item_synced", "item_id": 106}},
            "ev_0067": {"bot_prefix": {"bot": "Lead", "text": "请跟进", "is_legacy_prefix": False}},
            "ev_0068": {"invalid": [{"kind": "escalate", "value": "Planner", "reason": "malformed_line"}]},
            "ev_0069": {"invalid": [{"kind": "bridge_state", "value": "unknown", "reason": "invalid_state"}]},
            "ev_0070": {"bridge_state": {"state": "needs_owner", "item_id": 106}},
            "ev_0104": {"rollover_relays": [{"from": "sess-anon-a1"}]},
        }
        for event_id, text in DECODED_CORPUS.items():
            with self.subTest(event_id=event_id):
                self.assertEqual(_compact(parse_headers(text)), expected[event_id])
        self.assertEqual(parse_escalate(DECODED_CORPUS["ev_0063"]), {"target": "Planner", "is_legacy_alias": False})
        self.assertEqual(parse_bridge_state(DECODED_CORPUS["ev_0065"]), {"state": "item_synced", "item_id": 106})
        self.assertEqual(parse_bot_prefix(DECODED_CORPUS["ev_0062"])["bot"], "Planner")
        self.assertEqual(parse_bot_prefix(DECODED_CORPUS["ev_0067"])["bot"], "Lead")
        self.assertIsNone(parse_escalate(DECODED_CORPUS["ev_0068"]))
        self.assertIsNone(parse_bridge_state(DECODED_CORPUS["ev_0069"]))
        self.assertEqual(parse_bridge_state(DECODED_CORPUS["ev_0070"]), {"state": "needs_owner", "item_id": 106})
        self.assertEqual(parse_rollover_relay(DECODED_CORPUS["ev_0104"]), {"from": "sess-anon-a1"})
        self.assertIsNone(parse_escalate(LINE_ANCHORED_RAW["ev_0063"]))
        self.assertIsNone(parse_bridge_state(LINE_ANCHORED_RAW["ev_0065"]))
        self.assertIsNone(parse_bot_prefix(LINE_ANCHORED_RAW["ev_0062"]))
        self.assertIsNone(parse_escalate(LINE_ANCHORED_RAW["ev_0068"]))
        self.assertIsNone(parse_bridge_state(LINE_ANCHORED_RAW["ev_0069"]))
        self.assertEqual(parse_rollover_relay(LINE_ANCHORED_RAW["ev_0104"]), {"from": "sess-anon-a1"})

    @unittest.skipUnless(CORPUS_PATH.is_file(), "real replay_corpus.json not present in this environment")
    def test_replay_corpus_readonly_consistency(self):
        before = CORPUS_PATH.stat()
        payload = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
        events = payload["events"]
        self.assertEqual(len(events), 112)
        by_id = {event["event_id"]: event for event in events}
        self.assertEqual(len(by_id), 112)
        for event_id, raw in EMBEDDED_RAW.items():
            self.assertEqual(by_id[event_id]["raw_command_or_hook"], raw)
        for event_id, raw in LINE_ANCHORED_RAW.items():
            self.assertEqual(by_id[event_id]["raw_command_or_hook"], raw)
        counts = {"actions": 0, "scopes": 0, "waits": 0, "reviews": 0, "rounds": 0, "tiers": 0,
                  "rollover_relays": 0, "issue_ids": 0, "ticket_ids": 0, "project_ids": 0, "milestone_ids": 0}
        protocol_events = set()
        for event in events:
            event_id = event["event_id"]
            raw = event["raw_command_or_hook"]
            result = parse_headers(raw)
            actual = _compact(result)
            expected = CORPUS_EXPECTED.get(event_id, {})
            with self.subTest(event_id=event_id):
                self.assertEqual(actual, expected)
                self.assertEqual(result["invalid"], [])
                self.assertEqual(result["deprecated"], [])
                self.assertIsNone(result["escalate"])
                self.assertIsNone(result["bridge_state"])
                self.assertIsNone(result["bot_prefix"])
                self.assertEqual(result["gate_bind"]["status"], "absent")
            if expected:
                protocol_events.add(event_id)
            for key in ("actions", "scopes", "waits", "reviews", "rounds", "tiers", "rollover_relays"):
                counts[key] += len(result[key])
            for key in ("issue_ids", "ticket_ids", "project_ids", "milestone_ids"):
                counts[key] += len(result["anchors"][key])
        self.assertEqual(protocol_events, set(CORPUS_EXPECTED))
        self.assertEqual(counts, {"actions": 11, "scopes": 11, "waits": 1, "reviews": 7, "rounds": 7, "tiers": 1,
                                  "rollover_relays": 1, "issue_ids": 5, "ticket_ids": 5, "project_ids": 2, "milestone_ids": 1})
        after = CORPUS_PATH.stat()
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        self.assertEqual(CORPUS_PATH.read_text(encoding="utf-8"), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    unittest.main()
