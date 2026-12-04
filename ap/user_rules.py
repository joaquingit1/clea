"""Workspace preferences authored in Settings or learned from the operator's own case chat."""
from __future__ import annotations

import hashlib
import re

from . import claude, db, site
from .core import CFG, VAR, now

SCOPES = {
    "messages": {"reply", "draft", "announce", "publish_text", "pr_scrub", "digest", "style", "proposal", "social_reply"},
    "reviews": {"review", "review_verify", "comments", "comments_verify", "critique"},
    "development": {"build", "fix", "self_verify", "verify", "verify_done", "plan", "reproduce"},
    "intake": {"triage", "triage2", "scan", "scan_verify", "patrol", "context", "prioritize", "backfill", "vet", "dupcase", "dupcheck", "review_relevance"},
    "investigation": {"investigate", "telemetry", "report", "pregate", "ci-diagnose"},
}
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["standing", "has_case_request", "scope", "rule", "condition"],
          "properties": {"standing": {"type": "boolean"}, "has_case_request": {"type": "boolean"}, "scope": {"enum": list(SCOPES) + ["general"]},
                         "rule": {"type": "string"}, "condition": {"type": "string"}}}
PREFERENCE = re.compile(r"\b(always|never|should(?:n.t)?|must|remember|prefer|avoid|from now on|as a rule|"
                        r"keep|don.t include|only include|only use|instead of|stop (?:using|including)|"
                        r"siempre|nunca|deber[ií]an?|deben?|record[aá]|prefiero|evit[aá]|a partir de ahora|"
                        r"en adelante|regla|no (?:incluyas|incluyan|pongas)|solo (?:inclu[ií]|us[aá]))\b", re.I)


def maybe_standing(text: str) -> bool:
    return len(text) <= 4000 and bool(PREFERENCE.search(text))


def _ensure():
    # Also works on a worker whose SQLite connection predates a hot reload.
    db.x("""CREATE TABLE IF NOT EXISTS workspace_rule_edits (
            rule_id INTEGER PRIMARY KEY, original_lane TEXT, input_key TEXT, source_item INTEGER, revision INTEGER DEFAULT 1)""")
    db.x("CREATE UNIQUE INDEX IF NOT EXISTS workspace_rule_input ON workspace_rule_edits(input_key)")


def listing() -> list[dict]:
    _ensure()
    return [dict(r) for r in db.q("""SELECT r.id,r.lane,r.text,r.trigger,r.status,e.source_item,coalesce(e.revision,0) revision
        FROM rules r LEFT JOIN workspace_rule_edits e ON e.rule_id=r.id
        WHERE r.status IN ('active','paused') ORDER BY (e.rule_id IS NOT NULL) DESC,r.id DESC""")]


def save(body: dict, item: int | None = None) -> dict | None:
    _ensure()
    rid = body.get("id")
    row = None
    if rid is not None:
        row = db.q1("""SELECT r.*,coalesce(e.revision,0) revision FROM rules r LEFT JOIN workspace_rule_edits e ON e.rule_id=r.id
                       WHERE r.id=? AND r.status IN ('active','paused')""", rid)
        if row is None:
            raise ValueError(site.t("Rule unavailable", "Regla no disponible"))
    toggle = "enabled" in body
    if toggle:
        if row is None or type(body["enabled"]) is not bool:
            raise ValueError(site.t("Choose a rule", "Elegí una regla"))
    else:
        text = body.get("text")
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 4000:
            raise ValueError(site.t("Enter 1–4000 characters", "Escribí entre 1 y 4000 caracteres"))
        key = hashlib.sha256(" ".join(text.casefold().split()).encode()).hexdigest()
        if rid is None:
            found = db.q1("SELECT rule_id FROM workspace_rule_edits WHERE input_key=?", key)
            if found:
                return next(r for r in listing() if r["id"] == found["rule_id"])
        mode = "case chat; decide if a lasting preference was expressed" if item is not None else "explicit Settings rule"
        out = claude.lean("formalize_rule", mode + "\nOutput language: " + site.t("English", "Spanish") + "\nOperator text:\n" + text,
                          model="haiku", cwd=str(VAR), schema=SCHEMA, tools=(), item_id=item, timeout=75)
        if item is not None and out.get("standing") is False:
            return None
        rule, trigger, scope = (str(out.get(k) or "").strip() for k in ("rule", "condition", "scope"))
        if scope not in {*SCOPES, "general"} or not rule or len(rule) > 600 or len(trigger) > 300:
            raise ValueError(site.t("Could not formalize the rule", "No se pudo formalizar la regla"))
    with db.tx():
        if row is not None:
            db.x("INSERT OR IGNORE INTO workspace_rule_edits(rule_id,original_lane,revision) VALUES(?,?,0)", rid, row["lane"])
            expected = body.get("revision", row["revision"])
            if not db.conn().execute("UPDATE workspace_rule_edits SET revision=revision+1 WHERE rule_id=? AND revision=?",
                                     (rid, expected)).rowcount:
                raise ValueError(site.t("Rule changed. Reload and try again.", "La regla cambió. Recargá y volvé a intentar."))
        if toggle:
            db.x("UPDATE rules SET status=? WHERE id=?", "active" if body["enabled"] else "paused", rid)
        elif row is not None:
            db.x("UPDATE rules SET text=?,trigger=?,lane=? WHERE id=?", rule, trigger, "workspace-" + scope, rid)
            db.x("UPDATE workspace_rule_edits SET input_key=? WHERE rule_id=?", key, rid)
        else:
            same = db.q1("""SELECT r.id FROM rules r JOIN workspace_rule_edits e ON r.id=e.rule_id
                         WHERE e.input_key=? OR (r.lane=? AND r.text=? AND r.trigger=?) LIMIT 1""", key, "workspace-" + scope, rule, trigger)
            if same:
                rid = same["id"]
            else:
                rid = db.x("INSERT INTO rules(lane,text,trigger,status,created_at,activated_at) VALUES(?,?,?,'active',?,?)",
                           "workspace-" + scope, rule, trigger, now(), now())
                db.x("INSERT INTO workspace_rule_edits(rule_id,input_key,source_item) VALUES(?,?,?)", rid, key, item)
    saved = next(r for r in listing() if r["id"] == rid)
    if item is not None and not toggle:
        saved["has_case_request"] = out.get("has_case_request", False)
    return saved


def pack(lane: str) -> str:
    role = lane.removeprefix("claude-")
    if role.startswith("agent-"):
        return ""  # Muse already selects this call's actual lane.
    tags = {role, *role.split("-")}
    scopes = ["workspace-general", *["workspace-" + scope for scope, roles in SCOPES.items() if roles & tags]]
    rows = db.q(f"SELECT text,trigger FROM rules WHERE status='active' AND lane IN ({','.join('?' for _ in scopes)}) ORDER BY id", *scopes)
    return "\n".join(f"- When {r['trigger']}: {r['text']}" if r["trigger"] else f"- {r['text']}" for r in rows)


def apply_to_prompt(lane: str, prompt: str) -> str:
    """Read the current preferences when a fast or resumed session receives its message."""
    rules = pack(lane)
    if rules:
        return f"## Workspace rules (apply only when their condition matches)\n{rules}\n\n{prompt}"
    return prompt


def legacy_pack(lane, path):
    _ensure()
    if not db.q1("SELECT 1 FROM workspace_rule_edits WHERE original_lane=? LIMIT 1", lane):
        return path.read_text().strip() if path.exists() else ""
    # An edited learned rule may still be in last night's file. Resolve that lane from its current records.
    lines = []
    size = 0
    for r in db.q("SELECT text,trigger FROM rules WHERE status='active' AND lane=? ORDER BY json_array_length(evidence) DESC,id", lane):
        line = f"- {r['text']} (when: {r['trigger']})"
        size += len(line)
        if size > CFG["learning"]["pack_max_chars"]:
            break
        lines.append(line)
    return "\n".join(lines)
