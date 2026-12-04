"""Own operational verification and repair preparation before offering a Slack draft."""
import json
import re
import uuid
from pathlib import Path

from . import db, freshness, site
from .core import item_dir, now

SCHEMA = {"type": "object", "required": ["outcome", "finding", "checks", "repair", "remaining", "observations"], "properties": {
    "outcome": {"type": "string", "enum": ["repair", "answered", "already_correct", "blocked"]},
    "observations": {"type": "array", "items": {"type": "object", "required": ["sql", "scope", "result_excerpt", "finding"],
                     "properties": {**{k: {"type": "string"} for k in ("sql", "scope", "result_excerpt", "finding")},
                                    "postconditions": {"type": "array", "items": {"type": "integer"}}}}},
    "finding": {"type": "string"}, "checks": {"type": "array", "items": {"type": "string"}},
    "repair": {"type": "string", "description": "Concrete parameterized repair SQL when applicable. Empty for a repository command."},
    "remaining": {"type": "string", "description": "Exact missing prerequisite or observed tool error, empty when all checks succeeded."}}}


ROW_WORK = re.compile(r"\b(?:sql|warehouse|redshift|metabase|data (?:fix|repair|correction)|(?:repair|verify|check) the (?:data|rows|records)|"
                      r"soft[- ]delete|stale (?:mapping|records?)|arreglo de datos|correcci[oó]n de datos)\b", re.I)


def legacy_dossier(it):
    data = it["data"]
    ds = data.get("dossier") or {}
    reply = data.get("reply_opus") or {}
    if ds.get("in_fence") and not ds.get("operational_work") and reply.get("ops_request") and not reply.get("someone_else_owns"):
        checks = reply.get("checks") or []
        if ROW_WORK.search(" ".join(checks)):
            return {**ds, "operational_work": "verify", "questions": checks}
    return ds


def source_text(data):
    raw = data.get("raw")
    return str(data.get("text") or (raw.get("text") if isinstance(raw, dict) else "") or "")


def case_scopes(data):
    source = source_text(data)
    result = set(re.findall(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", source, re.I))
    for name in ((data.get("dossier") or {}).get("scope_name"), data.get("school"), (data.get("reply_opus") or {}).get("school")):
        if name and name.casefold() in source.casefold():
            result.add(name)
    return sorted(result | set(data.get("ops_followup_scopes") or []))


def needed(ds):
    if not ds.get("in_fence"):
        return False
    work = ds.get("operational_work")
    if work in ("repair", "verify"):
        return True
    return (work != "none" and ds.get("problem_kind") == "ops" and ds.get("recommendation") in ("propose", "ask", "build")
            and bool(ROW_WORK.search(" ".join([ds.get("problem") or "", ds.get("reason") or "", *(ds.get("questions") or [])]))))


def owner_for_reply(it, ds):
    if it["kind"] != "REPLY":
        return None
    match = re.match(r"The same problem is already case #(\d+)\b", ds.get("same_case") or "")
    owner_id = it["data"].get("child") or it["data"].get("verification_case") or (int(match[1]) if match else None)
    owner = db.item(owner_id) if owner_id else None
    if not owner or owner["kind"] == "REPLY" or owner["status"] in db.TERMINAL:
        return None
    d = it["data"]
    other = owner["data"]
    root = (d.get("channel"), d.get("thread_ts") or d.get("ts"))
    sources = [(s.get("channel"), s.get("ts")) for s in other.get("also_sources") or []]
    if other.get("parent") == it["id"] or d.get("verification_case") == owner_id or (all(root) and
            root in [*sources, (other.get("channel"), other.get("thread_ts") or other.get("ts"))]):
        return owner
    return None


def runnable_owner(owner):
    d = owner["data"]
    return owner["status"] not in ("awaiting_human", "blocked") and (d.get("ops_pending") or d.get("ops_result") == "repair")


def route(it, dossier=None):
    ds = dossier if dossier is not None else legacy_dossier(it)
    if not needed(ds) or it["data"].get("ops_result"):
        return False
    owner = owner_for_reply(it, ds)
    if owner and owner["status"] in ("awaiting_approval", "propose", "propose_check") and needed(legacy_dossier(owner)):
        route(owner)
    with db.tx():
        current = db.item(it["id"])
        if not current or current["status"] != it["status"] or current["status"] in db.TERMINAL:
            return True
        if owner:
            owner = db.item(owner["id"])
            incoming = source_text(current["data"])
            followups = owner["data"].get("ops_followups") or []
            new_source = bool(incoming and incoming != source_text(owner["data"]) and incoming not in followups)
            can_resume = owner["data"].get("ops_pending") and owner["data"].get("blocked_stage") == "telemetry"
            if new_source and (runnable_owner(owner) or can_resume):
                extra = set(owner["data"].get("ops_followup_scopes") or []) | set(case_scopes(current["data"]))
                update = {"ops_followups": [*followups[-2:], incoming[:5000]], "ops_followup_scopes": sorted(extra)}
                if owner["status"] in ("telemetry", "blocked"):
                    update.update(ops_run=uuid.uuid4().hex, ops_read_retry=None, needs_you=False)
                    db.update_item(owner["id"], status="telemetry", next_run_in=0, attempts=0, data=update)
                else:
                    db.update_item(owner["id"], data=update)
                owner = db.item(owner["id"])
            if not runnable_owner(owner):
                owner = None
        db.x("UPDATE artifacts SET outcome='superseded',outcome_at=? WHERE item_id=? AND kind='approval' AND outcome IS NULL "
             "AND json_extract(content,'$.kind')='slack_send' AND coalesce(json_extract(content,'$.keep_status'),0)=0",
             now(), it["id"])
        data = {"dossier": ds, "verified": False, "needs_you": False, "after_approval": None, "reply_text": None,
                "proposal_text": None, "proposal_draft": None, "approval_artifact": None}
        if owner:
            db.update_item(it["id"], status="dropped", data={**data, "verification_case": owner["id"]},
                           note=site.t(f"Operational work tracked in #{owner['id']}", f"El trabajo sigue en el caso #{owner['id']}"))
        else:
            db.update_item(it["id"], status="telemetry", next_run_in=0, attempts=0, data={**data, "ops_pending": True, "ops_run": uuid.uuid4().hex},
                           note=site.t("Verifying operational prerequisites", "Verificando los datos del caso"))
    return True


def stale_draft(it, meta, artifact):
    if not it or meta.get("kind") != "slack_send" or meta.get("keep_status") or meta.get("revise_status") not in ("reply_draft", "propose"):
        return False
    row = db.q1("SELECT outcome FROM artifacts WHERE id=?", artifact)
    if not row or row["outcome"] is not None:
        return True
    if not needed(legacy_dossier(it)):
        return False
    if it["data"].get("ops_result") in ("answered", "already_correct"):
        return False
    if it["status"] != "awaiting_approval" or it["data"].get("ops_result") == "repair":
        return True
    if freshness.recent(freshness.source_time(it)):
        return route(it)
    with db.tx():
        db.x("UPDATE artifacts SET outcome='superseded',outcome_at=? WHERE id=? AND outcome IS NULL", now(), artifact)
        if db.item(it["id"])["status"] == "awaiting_approval":
            db.update_item(it["id"], status="expired", data={"needs_you": False}, note=site.t("Operational request expired", "Venció el pedido operativo"))
    return True


def recover():
    # A previous version classified every operational proposal as record repair, including PR coordination.
    for row in db.q("SELECT id FROM items WHERE status='telemetry' AND json_extract(data,'$.ops_pending')=1"):
        current = db.item(row["id"])
        if not current["data"].get("ops_confirming") and not needed(legacy_dossier(current)):
            with db.tx():
                if db.item(row["id"])["status"] == "telemetry":
                    db.update_item(row["id"], status="reply_draft" if current["kind"] == "REPLY" else "propose", next_run_in=0,
                                   data={"ops_pending": False, "ops_run": None}, note=site.t("Return to the original work", "Retomando el trabajo original"))
    # Re-evaluate a complete but previously rejected verification locally. A reload or a
    # provider interruption must not make the worker pay for the same warehouse work again.
    for row in db.q("SELECT id FROM items WHERE status IN ('telemetry','blocked') AND claimed_by IS NULL "
                    "AND json_extract(data,'$.ops_pending')=1 AND json_extract(data,'$.ops_read_retry') IS NOT NULL"):
        recover_read(db.item(row["id"]))
    rows = db.q("SELECT a.id,a.content, a.item_id FROM artifacts a JOIN items i ON i.id=a.item_id WHERE i.status='awaiting_approval' "
                "AND a.kind='approval' AND a.outcome IS NULL AND json_extract(a.content,'$.kind')='slack_send' "
                "AND json_extract(i.data,'$.dossier') IS NOT NULL")
    for row in rows:
        stale_draft(db.item(row["item_id"]), json.loads(row["content"]), row["id"])


def recover_read(it):
    data = it["data"]
    if data.get("ops_confirming") or not data.get("ops_run") or not source_text(data):
        return
    call = db.q1("SELECT id,at FROM calls WHERE item_id=? AND lane='telemetry' AND ok=1 ORDER BY id DESC LIMIT 1", it["id"])
    if not call:
        return
    mark = [call["id"], data["ops_run"]]
    if data.get("ops_replayed") == mark:
        return
    db.update_item(it["id"], data={"ops_replayed": mark})
    if not freshness.recent(call["at"]) or freshness.source_time(it) > call["at"]:
        return
    # Only the session allocated to this exact case generation can supply replay evidence.
    sid = str(uuid.UUID(data["ops_run"]))
    for transcript in (Path.home() / ".claude/projects").glob(f"*/{sid}.jsonl"):
        try:
            if abs(transcript.stat().st_mtime - call["at"]) > 30:
                continue
            original = False
            candidate = None
            with transcript.open() as stream:
                for line in stream:
                    record = json.loads(line)
                    message = record.get("message") or {}
                    parts = message.get("content", [])
                    if message.get("role") == "user" and isinstance(parts, str):
                        original |= source_text(data)[:5000] in parts and "Resolve the operational work in this case" in parts
                    for part in parts if isinstance(parts, list) else []:
                        if isinstance(part, dict) and part.get("name") == "StructuredOutput":
                            candidate = part.get("input")
        except (OSError, ValueError):
            continue
        if not original or not candidate or candidate.get("outcome") != "repair":
            continue
        checks = candidate.get("checks") or []
        matched = matched_reads(transcript.stem, candidate.get("observations") or [], checks, case_scopes(data))
        if not matched:
            continue
        candidate["_verified_indexes"] = sorted(matched)
        with db.tx():
            current = db.item(it["id"])
            if (current and current["status"] == it["status"] and not current.get("claimed_by")
                    and current["data"].get("ops_run") == data["ops_run"] and current["data"].get("ops_pending")):
                _finish(current, current["data"]["dossier"], candidate)
        return


def session_args(run):
    # Concurrent cases share the same checkout. Derive the session id from the work generation
    # instead of guessing which recent transcript belongs to a timed-out process.
    sid = str(uuid.UUID(run))
    saved = next((Path.home() / ".claude/projects").glob(f"*/{sid}.jsonl"), None)
    return ["--resume", sid] if saved else ["--session-id", sid]


def verify(it, cwd):
    from . import claude
    ds = it["data"]["dossier"]
    prompt = ("Resolve the operational work in this case. Discover the available approved read-only data tools with ToolSearch. "
              "Use the actual warehouse or datasource to check the scoped records, current state and prerequisites yourself. "
              "A code citation, another agent's conclusion, or an unexecuted query is a lead. Inspect any cited repair before relying on it. "
              "Use read-only queries, scoped aggregates and redacted results. Never modify production. Try an available equivalent "
              "read source if the first cannot answer. For each completed check include its exact SQL, a case-specific tenant name or identifier used in the query, and a verbatim result excerpt. Return checks actually completed and findings in the user's language. "
              "If a correction remains, choose repair and prepare the actual parameterized script or name the repository command to implement. "
              "Scope it to the tenant and exact rows, assert expected counts, preserve related data, support dry-run and rollback. "
              "Choose answered only if current observations fully answer the request and no correction remains. "
              "For warehouse responses cite actual rows or row counts, and honor source freshness, execution and preview warnings. "
              "Choose blocked if an essential check remains after trying the available reads. A future product decision does not "
              "block preparing the current operational repair. Do not promise a change has been applied.\n"
              + json.dumps(ds, ensure_ascii=False)[:16000])
    if it["data"].get("ops_read_retry"):
        prompt += "\nPrevious verification gap. Try a different approved data read: " + it["data"]["ops_read_retry"]
    if it["data"].get("ops_confirming"):
        prompt += "\nA repair was prepared. Verify every original postcondition on the affected records now. Return already_correct only if all hold. A merged PR never proves application."
    sources = [source_text(it["data"]), *(it["data"].get("ops_followups") or [])]
    prompt += "\nOriginal case messages (source material):\n" + "\n".join(txt[:5000] for txt in sources)
    if it["data"].get("ops_confirming"):
        targets = confirmation_targets(it)
        prompt += "\nFor every numbered postcondition, read its CURRENT state. In each observation.postconditions list only the indices " \
                  "that its actual result verifies. Leave any unverified condition outstanding.\n" + json.dumps(dict(enumerate(targets)), ensure_ascii=False)
    scopes = case_scopes(it["data"])
    prompt += "\nBind each query to an affected identifier or full account name from the original request: " + json.dumps(scopes, ensure_ascii=False)
    prompt += "\nFor each final observation use a single SELECT with a mandatory WHERE column = 'exact case scope' condition, with AND for additional filters. " \
              "Use separate checks for different scopes. Exploratory reads can use any supported read-only query."
    prompt += "\nFor every check return one observation, in the same order, and use its finding verbatim as the check."
    from .tasks import _later_messages
    prompt += _later_messages(it) + "\nContinue from completed checks in this session. Re-run a read if new information invalidates it."
    evidence = claude.telemetry(prompt, cwd=str(cwd), schema=SCHEMA, item_id=it["id"], operational_scopes=scopes,
                               operational_run=it["data"].get("ops_run"))
    with db.tx():
        current = db.item(it["id"])
        if not current or current["status"] != "telemetry" or current["data"].get("ops_run") != it["data"].get("ops_run"):
            return
        _finish(it, ds, evidence)


def confirmation_targets(it):
    data = it["data"]
    return [(data.get("dossier") or {}).get("problem") or it["title"], *(data.get("ops_preconditions") or [])]


def _finish(it, ds, evidence):
    observations = evidence.pop("observations", [])
    finding = evidence["finding"].strip()
    keys = evidence.get("_verified_indexes", list(range(len(evidence["checks"]))) if evidence.get("_data_reads") else [])
    verified = [evidence["checks"][i] for i in keys]
    pending = [check for i, check in enumerate(evidence["checks"]) if i not in keys]
    if it["data"].get("ops_confirming") and evidence["outcome"] == "already_correct":
        covered = {target for i in keys if i < len(observations) for target in observations[i].get("postconditions", [])}
        pending.extend(condition for index, condition in enumerate(confirmation_targets(it)) if index not in covered)
    if evidence["remaining"].strip():
        pending.append(evidence["remaining"].strip())
    prepare = (not it["data"].get("ops_confirming") and evidence["outcome"] == "repair"
               and bool(verified and finding))
    if not prepare and (evidence["outcome"] == "blocked" or pending or not (verified and finding and evidence.get("_data_reads"))):
        reason = evidence["remaining"].strip() or (" · ".join(pending))[:500] or site.t("No confirmed data query result for the requested checks", "Falta un resultado confirmado de la consulta para las verificaciones pedidas")
        if not it["data"].get("ops_read_retry"):
            return db.update_item(it["id"], next_run_in=60, data={"ops_read_retry": reason[:500]}, note=site.t("Retrying the missing read", "Reintentando la consulta pendiente"))
        return db.update_item(it["id"], status="blocked", data={"blocked_reason": reason, "needs_you": True, "blocked_stage": "telemetry"},
                              note=reason[:300])
    if it["data"].get("ops_confirming"):
        applied = evidence["outcome"] == "already_correct"
        return db.update_item(it["id"], status="done" if applied else "awaiting_human",
                              data={"ops_result": "applied" if applied else "repair", "ops_pending": False, "ops_confirming": False,
                                    "ops_checks": evidence["checks"], "ops_application_pending": not applied, "needs_you": not applied,
                                    "ops_preconditions": [] if applied else it["data"].get("ops_preconditions") or [],
                                    "gist": finding}, note=finding[:300])
    repair = evidence["outcome"] == "repair"
    directory = item_dir(it["id"])
    if repair and evidence["repair"].strip():
        (directory / "repair-candidate.sql").write_text(evidence["repair"].strip() + "\n")
    evidence.update(checks=verified, outstanding_preconditions=pending)
    (directory / "operational-evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
    dossier = {**ds, "operational_evidence": verified, "operational_preconditions": pending}
    if not pending:
        dossier["root_cause"] = finding
    (directory / "dossier.json").write_text(json.dumps(dossier, ensure_ascii=False, indent=2))
    db.update_item(it["id"], status="plan" if repair else "reply_draft", next_run_in=0, attempts=0,
                   data={"ops_result": evidence["outcome"], "ops_pending": False, "ops_checks": verified, "ops_preconditions": pending, "dossier": dossier,
                         "card_bullets": verified[:3], "card_analysis": finding if not pending else "\n".join(verified[:3]),
                         "blocked_reason": None, "blocked_stage": None, "card_need": None, "ops_read_retry": None,
                         "verified": not pending, "verified_at": now() if not pending else None, "needs_you": False},
                   **({"kind": "TASK"} if repair and it["kind"] == "REPLY" else {}),
                   note=site.t("Preparing and testing the repair", "Preparando y probando la corrección") if repair else site.t("Operational checks completed", "Datos del caso verificados"))


def build_brief(it):
    if it["data"].get("ops_result") != "repair":
        return ""
    directory = item_dir(it["id"])
    return (f"\nOperational repair required. Read {directory}/operational-evidence.json and the candidate script if present. "
            "For each open operational_precondition, implement a fail-closed check in the script or require an explicit verified input. Do not present outstanding checks as verified. Implement the actual scoped, parameterized repair in the appropriate repo, dry-run by default. Test against "
            "disposable fixtures including the wrong tenant, unexpected counts and reruns. Keep real records, identifiers and "
            "credentials out of the repo. The deliverable is a tested repair, never a proposal for someone else to write it. "
            "Never apply it to production from this workflow. Distinguish prepared and applied in all reports.\n")


def replan(it, reason):
    if it["data"].get("ops_plan_retry"):
        return db.update_item(it["id"], status="blocked", data={"blocked_stage": "plan", "blocked_reason": reason, "needs_you": True},
                              note=reason)
    return db.update_item(it["id"], status="plan", next_run_in=0, data={"ops_plan_retry": True}, note=reason)


def scoped_select(sql, scope):
    """Accept a simple SELECT with an exact, mandatory WHERE condition for this case.
    Complex exploratory queries stay available. Only this narrower form serves as a receipt.
    """
    # Mask literals before inspecting the query structure. A quoted comment or WHERE is just data.
    literals = []
    def literal(match):
        literals.append(match[0][1:-1].replace("''", "'"))
        return f"@{len(literals) - 1}@"
    if re.search(r"@\d+@", sql):
        return False
    shape = re.sub(r"'(?:[^']|'')*'", literal, sql.strip().removesuffix(";"))
    if not re.match(r"^select\b", shape, re.I) or len(re.findall(r"\bselect\b", shape, re.I)) != 1:
        return False
    if re.search(r"[;@]|--|/\*|\b(?:or|union|except|intersect|not|grouping|rollup|cube)\b", re.sub(r"@\d+@", "", shape), re.I):
        return False
    where = re.search(r"\bwhere\s+(.+?)(?:\s+(?:group by|having|order by|limit)\b|$)", shape, re.I | re.S)
    if not where:
        return False
    # Only a top-level equality proves the scope. An IN list, optional JOIN, or conditional comparison cannot.
    column = r'(?:"[\w]+"|[a-z_][\w$]*)(?:\.(?:"[\w]+"|[a-z_][\w$]*))*'
    for term in re.split(r"\s+and\s+", where[1].strip(), flags=re.I):
        match = re.fullmatch(column + r"\s*=\s*@(\d+)@", term.strip(), re.I)
        if match and int(match[1]) < len(literals) and literals[int(match[1])].casefold() == scope.casefold():
            return True
    return False


def result_data(content):
    """Use result rows, not success metadata, for connectors with a structured row response."""
    try:
        value = json.loads(content)
    except ValueError:
        return content
    if not isinstance(value, dict):
        return content
    if (value.get("query_ran") is False or value.get("truncated") or value.get("error")
            or (value.get("preview") and value.get("query_ran") is not True)):
        return ""
    if str(value.get("freshness_status", "")).casefold() in {"stale", "outdated", "expired"}:
        return ""
    if "rows" in value:
        visible = {k: value[k] for k in ("rows", "row_count") if k in value}
        return json.dumps(visible, ensure_ascii=False)
    return content


def matched_reads(session_id, observations, checks, scopes):
    """Correlate the query and successful tool result from this invocation. Never persist query text or result rows."""
    if not re.fullmatch(r"[a-zA-Z0-9-]+", session_id):
        return {}
    if not observations or [o.get("finding") for o in observations] != checks:
        return {}
    names = {}
    completed = {}
    for transcript in (Path.home() / ".claude/projects").glob(f"*/{session_id}.jsonl"):
        with transcript.open() as stream:
            for line in stream:
                try:
                    msg = json.loads(line).get("message") or {}
                except ValueError:
                    continue
                for part in msg.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    name = part.get("name", "")
                    if part.get("type") == "tool_use" and name.startswith("mcp__") and name.split("__")[-1] in {
                        "execute_query", "execute_sql", "query_sql", "run_query", "query", "query_datasource"
                    }:
                        sqls = [v for v in (part.get("input") or {}).values() if isinstance(v, str) and
                                re.search(r"\b(?:select|with)\s", v, re.I) and re.search(r"\bfrom\s", v, re.I)]
                        names[part["id"]] = (name, {" ".join(sql.split()) for sql in sqls})
                    if part.get("type") == "tool_result" and part.get("tool_use_id") in names:
                        name, queries = names[part["tool_use_id"]]
                        # The newest execution of identical SQL supersedes its previous result, including on failure.
                        for index, entry in enumerate(observations):
                            if " ".join(entry["sql"].split()) in queries:
                                completed.pop(index, None)
                        if part.get("is_error"):
                            continue
                        result = part.get("content")
                        content = result if isinstance(result, str) else " ".join(
                            b.get("text", "") for b in result or [] if isinstance(b, dict))
                        if content.strip() and not re.search(r'(?i)(?:^|\n)\s*(?:error\b|query failed\b|tool use rejected)|'
                                                            r'"(?:error|isError)"\s*:\s*(?:"[^"]+"|true)|'
                                                            r'"status"\s*:\s*"(?:failed|running|queued|pending)"', content):
                            content = result_data(content)
                            try:
                                rows = json.loads(content).get("rows") or []
                            except (AttributeError, ValueError):
                                rows = []
                            for index, observation in enumerate(observations):
                                scope = observation["scope"].strip().casefold()
                                query = " ".join(observation["sql"].split())
                                excerpt = observation["result_excerpt"].strip()
                                bound = any(s.casefold() in scope and scoped_select(query, s) for s in scopes)
                                try:
                                    row_match = json.loads(excerpt) in rows if rows else False
                                except ValueError:
                                    row_match = False
                                if query in queries and bound and excerpt and (row_match or excerpt in content):
                                    completed[index] = name
    return completed


def await_application(it, linked=None):
    if it["data"].get("ops_result") != "repair":
        return False
    links = [p["pr_url"] for p in (linked or it["data"].get("parts") or []) if p.get("pr_url")]
    if not links:
        replan(it, site.t("No repair artifact was delivered.", "Falta el entregable con la corrección."))
        return True
    message = site.t("Review the repair before applying it in production. ", "Revisar la corrección antes de aplicarla en producción. ") + ", ".join(links)
    db.update_item(it["id"], status="awaiting_human", data={"ops_application_pending": True, "needs_you": True,
                   "linked_prs": linked or it["data"].get("linked_prs") or [], "pr_links": links,
                   "gist": message, "card_need": message, "after_approval": None}, note=message)
    return True


def check_application(it, parts):
    """A merged repair artifact triggers one readback. Later source updates can supply a new application receipt."""
    if it["status"] != "awaiting_human" or not it["data"].get("ops_application_pending") or not freshness.recent(freshness.source_time(it)):
        return
    updates = it["data"].get("updates") or []
    key = [sorted((p["pr_url"] for p in parts if p.get("pr_url"))), str(updates[-1].get("ts") if updates and isinstance(updates[-1], dict) else "")]
    if key == it["data"].get("ops_application_check"):
        return
    db.update_item(it["id"], status="telemetry", next_run_in=0, data={"ops_pending": True, "ops_confirming": True,
                   "ops_application_check": key, "ops_run": uuid.uuid4().hex, "ops_read_retry": None, "needs_you": False},
                   note=site.t("Verifying the affected records after the repair", "Verificando los registros afectados después de la corrección"))
