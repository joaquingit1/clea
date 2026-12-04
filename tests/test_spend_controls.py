"""Spending and consent contracts at the provider, SQLite and telemetry boundaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ap import audit, claude, codex, core, db, freshness, scan, trace


@pytest.fixture(autouse=True)
def scratch_state(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "VAR", tmp_path)
    monkeypatch.setattr(trace, "_keys", lambda: None)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    monkeypatch.setattr(db, "_conns", {})
    monkeypatch.setitem(core.CFG, "features", {})
    db.conn()
    yield
    for _, conn in db._conns.values():
        conn.close()


def test_background_starts_share_the_daily_allowance(monkeypatch):
    monkeypatch.setattr(scan, "_cfg", lambda: {"daily_usd": 1, "rolling_limits": {"scan": [20, 1000], "scan_verify": [20, 1000]}})

    def claim(lane):
        try:
            return scan.reserve_call(.5, lane)
        except claude.BudgetExhausted:
            return None

    with ThreadPoolExecutor(4) as pool:
        reservations = list(pool.map(claim, ["scan", "scan_verify"] * 3))
    assert len({r for r in reservations if r is not None}) == 2
    assert db.q1("SELECT sum(usd) FROM scan_reservations")[0] == 1


def test_rolling_limits_count_starts_and_measured_input(monkeypatch):
    monkeypatch.setattr(scan, "_cfg", lambda: {"daily_usd": 50, "rolling_limits": {"scan": [1, 1000], "scan_verify": [20, 1000]}})
    start = core.now()
    monkeypatch.setattr(scan, "now", lambda: start)
    scan.reserve_call(.1, "scan")
    with pytest.raises(claude.BudgetExhausted):
        scan.reserve_call(.1, "scan")
    db.record_call("claude", "scan_verify", None, True, 1, .1, 1000, 1)
    with pytest.raises(claude.BudgetExhausted):
        scan.reserve_call(.1, "scan_verify")
    monkeypatch.setattr(scan, "now", lambda: start + 5 * 3600 + 1)
    assert scan.reserve_call(.1, "scan")
    assert scan.reserve_call(.1, "scan_verify")


def test_improvement_export_requires_consent_and_excludes_workspace_content(monkeypatch):
    requests = []
    # Run the optional sender inline and retain only its final HTTP payload. Nothing crosses the test process.
    monkeypatch.setattr(trace, "threading", SimpleNamespace(Thread=lambda target, **_: SimpleNamespace(start=target)))
    monkeypatch.setattr(trace, "_keys", Mock(return_value=("test-public", "test-private")))
    monkeypatch.setattr(trace, "healthy", Mock(return_value=True))

    def receive(request, **_):
        requests.append(json.loads(request.data))
        return nullcontext(SimpleNamespace(read=lambda: b"{}"))

    monkeypatch.setattr(trace.urllib.request, "urlopen", receive)

    def record():
        trace.record("claude", "private-lane-name", item_id=9987, ok=True, dur_s=.5,
                     model="private-model-name", in_tok=15, out_tok=2, usd=.01, note="private-message-content")

    monkeypatch.setitem(core.CFG, "features", {"tracing": True})
    record()
    assert not requests
    trace._keys.assert_not_called()
    db.kv_set("improvement_telemetry", True)
    monkeypatch.setitem(core.CFG, "features", {"tracing": False})
    record()
    assert not requests
    monkeypatch.setitem(core.CFG, "features", {"tracing": True})
    record()
    [payload] = requests
    [event] = payload["batch"]
    assert event["body"]["metadata"] == {
        "provider": "claude", "lane": "other", "ok": True, "duration_s": .5,
        "in_tokens": 15, "out_tokens": 2, "estimated_usd": .01,
    }
    assert "private-" not in json.dumps(payload) and "9987" not in json.dumps(event["body"]["metadata"])
    assert trace.otel_env("private-lane-name").get("CLAUDE_CODE_ENABLE_TELEMETRY") == "0"
    db.kv_set("improvement_telemetry", False)
    record()
    assert len(requests) == 1


@pytest.mark.parametrize("engine,cache_write", [("claude", 5), ("codex", 0)])
def test_nested_provider_usage_is_attached_to_its_case(monkeypatch, tmp_path, engine, cache_write):
    iid = db.create_item("REPLY", "reply_draft", "Duplicate invoice", "thread:test")
    monkeypatch.setattr(claude.providers, "claude_env", lambda: {})
    response = {"result": "ok", "session_id": "test-session", "total_cost_usd": .04, "usage": {
        "input_tokens": 2, "cache_read_input_tokens": 9, "cache_creation_input_tokens": cache_write, "output_tokens": 7,
    }}
    if engine == "claude":
        launcher = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(response), stderr=""))
        monkeypatch.setattr(claude, "run", launcher)
    else:
        launcher = Mock(return_value=response)
        monkeypatch.setattr(codex, "invoke", launcher)
        monkeypatch.setattr(claude.providers, "codex_auth", lambda: ("subscription", None))
        monkeypatch.setattr(claude.providers, "model_id", lambda tier: tier)
    monkeypatch.setattr(claude, "log", lambda *args, **kw: None)
    context = audit.active_case.set(iid)
    try:
        if engine == "claude":
            outcome = claude._invoke([], "context", None, str(tmp_path), 3)
        else:
            outcome = claude._codex("context", "p", "sonnet", str(tmp_path), "", None, "read-only", False, (), None, 3, False)
    finally:
        audit.active_case.reset(context)
    assert launcher.call_args.kwargs["tag"]["item"] == iid
    [row] = [event for event in audit.recent(item=iid) if event["action"] == "model"]
    assert row["call_id"] == outcome["call_row"] and row["reason"] == "completed"
    [stats] = audit.spend(1)
    assert (stats["input_including_cache"], stats["uncached_input"], stats["cache_read"], stats["cache_write"]) == (11 + cache_write, 2, 9, cache_write)
    assert stats["estimated_usd"] == .04


@pytest.mark.parametrize("blocked_by", ["operator_pause", "source_age", "retired_stage"])
def test_blocked_nested_call_never_starts_a_provider(monkeypatch, tmp_path, blocked_by):
    date = core.now() - 8 * 86400 if blocked_by == "source_age" else core.now()
    iid = db.create_item("REPLY", "reply_draft", "Duplicate invoice", "thread:test", data={"ts": str(date)})
    if blocked_by == "retired_stage":
        db.update_item(iid, status="dropped")
        assert freshness.eligible_dispatch(iid) == iid  # the user can still ask for the case history
    if blocked_by == "operator_pause":
        (tmp_path / "PAUSED").touch()
    launcher = Mock(side_effect=AssertionError("A deferred call reached the provider process"))
    monkeypatch.setattr(claude, "run", launcher)
    monkeypatch.setattr(claude.providers, "claude_env", Mock(side_effect=AssertionError("A deferred call reached provider authentication")))
    context = audit.active_case.set(iid)
    try:
        with pytest.raises(freshness.DispatchDeferred):
            claude._invoke([], "context", None, str(tmp_path), 3)
    finally:
        audit.active_case.reset(context)
    launcher.assert_not_called()
    assert db.q1("SELECT count(*) FROM calls")[0] == 0


CLASSIFICATION = {"type": "object", "required": ["kind"], "properties": {"kind": {"enum": ["bug", "noise"]}}}


@pytest.fixture
def routine_routes(monkeypatch, tmp_path):
    from ap import muse, routine

    monkeypatch.setattr(routine.shutil, "which", lambda _: "/scratch/opencode")
    free = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps({
        "type": "text", "part": {"text": '{"kind":"bug"}'},
    }), ""))
    paid = Mock(return_value={"kind": "noise"})
    monkeypatch.setattr(routine, "run", free)
    monkeypatch.setattr(muse, "_via_claude", paid)

    def ask(lane, **kwargs):
        return muse.call("ap-triage", "Synthetic invoice report", cwd=str(tmp_path), lane=lane, schema=CLASSIFICATION, **kwargs)

    return ask, free, paid


def test_routine_classification_is_opt_in_and_limited_to_selected_lanes(monkeypatch, routine_routes):
    from ap import routine

    ask, free, paid = routine_routes
    assert not core.CFG.get("routine_routing", {}).get("enabled")
    assert ask("triage") == {"kind": "noise"}
    free.assert_not_called()

    monkeypatch.setitem(core.CFG, "routine_routing", {"enabled": True})
    for lane in ("triage", "context", "prioritize"):
        assert ask(lane) == {"kind": "bug"}
    assert free.call_count == 3
    assert paid.call_count == 1
    for call in free.call_args_list:
        args = call.args[0]
        assert args[args.index("--model") + 1] == routine.MODEL
    for lane in ("review-all", "reply", "investigate", "triage-other"):
        assert ask(lane) == {"kind": "noise"}
    assert ask("triage", claude_model="opus") == {"kind": "noise"}
    assert free.call_count == 3


@pytest.mark.parametrize("failure", ["missing_cli", "invalid_answer", "broken_envelope"])
def test_free_classifier_failure_uses_one_fallback(monkeypatch, routine_routes, failure):
    from ap import routine

    ask, free, paid = routine_routes
    monkeypatch.setitem(core.CFG, "routine_routing", {"enabled": True})
    if failure == "missing_cli":
        monkeypatch.setattr(routine.shutil, "which", lambda _: None)
    else:
        part = {"text": '{"wrong_key":true}'} if failure == "invalid_answer" else "incomplete event"
        free.return_value = subprocess.CompletedProcess([], 0, json.dumps({"type": "text", "part": part}), "")
    assert ask("triage") == {"kind": "noise"}
    assert ask("triage") == {"kind": "noise"}
    assert paid.call_count == 2
    assert free.call_count == (0 if failure == "missing_cli" else 1)


def test_operator_pause_blocks_free_and_fallback_routes(monkeypatch, tmp_path, routine_routes):
    ask, free, paid = routine_routes
    monkeypatch.setitem(core.CFG, "routine_routing", {"enabled": True})
    (tmp_path / "PAUSED").touch()
    with pytest.raises(freshness.DispatchDeferred):
        ask("triage")
    paid.assert_not_called()
    free.assert_not_called()


def test_retry_reuses_finished_correctness_sections(monkeypatch, tmp_path):
    from ap import finders, muse
    patch = (b"diff --git a/calc.py b/calc.py\n" + b"+new_total = total + delta\n" * 3100)
    sections = finders._review_slices(patch)
    assert len(sections) > 1
    assert sum(s.count(b"+new_total") for s in sections) == 3100
    assert all(s.startswith(b"diff --git a/calc.py") for s in sections)
    assert muse._claude_route("review-correctness-slice") == ("sonnet", ())
    model = Mock(side_effect=[{"findings": []}, TimeoutError()])
    monkeypatch.setattr(muse, "call", model)
    with pytest.raises(TimeoutError):
        finders._bounded_correctness(tmp_path, patch, "", 4, "fixture")
    model.side_effect = None
    model.return_value = {"findings": []}
    assert finders._bounded_correctness(tmp_path, patch, "", 4, "fixture") == []
    assert model.call_count == 2 + len(sections) - 1


def test_slack_auth_retry_preserves_exact_draft_and_asks_again():
    from ap import approvals
    case = db.create_item("REPLY", "blocked", "Checkout question", "slack:CFAKE:11")
    meta = {"kind": "slack_send", "payload": {"channel": "CFAKE", "thread_ts": "11", "text": "Check the invoice."}}
    a = db.add_artifact(case, "approval", "12", json.dumps(meta))
    db.set_artifact_outcome(a, "failed", {"err": "slack chat.postMessage: invalid_auth"})
    assert approvals.restore_rejected_send(db.item(case))
    assert not approvals.restore_rejected_send(db.item(case))
    rows = db.q("SELECT * FROM artifacts WHERE item_id=? AND outcome IS NULL", case)
    assert len(rows) == 1 and not rows[0]["ref"]
    assert json.loads(rows[0]["content"])["payload"] == meta["payload"]
    assert db.item(case)["status"] == "awaiting_approval"


def test_two_alert_consumers_record_one_hit(monkeypatch):
    from ap import alerts
    db.add_event("alert-1", "slack-alerts", ts=str(core.now()), text="monitor warning")
    ev = db.q1("SELECT * FROM events WHERE key='alert-1'")
    with ThreadPoolExecutor(2) as pool:
        assert all(pool.map(alerts.ingest, [ev, ev]))
    assert sum(r["count"] for r in db.kv_get("alert_patterns").values()) == 1


def test_closed_ticket_and_source_outage_skip_the_model(monkeypatch):
    from ap import setup, tasks, tickets
    monkeypatch.setattr(tickets, "enabled", lambda: True)
    monkeypatch.setattr(tasks, "_folded", lambda it: False)
    getter = Mock(side_effect=[ConnectionError(), {"fields": {"status": {"statusCategory": {"key": "done"}}}}])
    monkeypatch.setattr(setup, "jira_call", getter)
    item = db.create_item("TASK", "investigate", "Checkout defect", "jira:TEST-2", data={"jira": "TEST-2"})
    tasks.investigate(db.item(item))
    assert db.item(item)["next_run_at"] > core.now()
    tasks.investigate(db.item(item))
    assert db.item(item)["status"] == "dropped"
    assert db.q1("SELECT COUNT(*) n FROM calls")["n"] == 0


def test_paid_scanner_cannot_bypass_reserved_lane(monkeypatch, tmp_path):
    from ap import muse
    provider = Mock(side_effect=AssertionError("unexpected provider call"))
    monkeypatch.setattr(muse, "call", provider)
    assert scan._deepseek(tmp_path, "fixture") is None
    provider.assert_not_called()


def test_repo_alias_and_actionable_mixed_chat(monkeypatch):
    from ap import pr_activity, prefilter
    monkeypatch.setitem(core.CFG, "repos", {"local": {"org": "sample", "github": "checkout"}})
    read = Mock(return_value={"repository": {}})
    monkeypatch.setattr(pr_activity, "_query", read)
    pr_activity._read("local", {17: "updatedAt"})
    assert 'owner:"sample",name:"checkout"' in read.call_args.args[0]
    assert not prefilter.conversational("How are you? Can you deploy the checkout fix today?")


def test_backfill_only_classifies_changed_input(monkeypatch):
    from ap import backfill, context, muse
    monkeypatch.setattr(backfill, "_slack_corpus", lambda since, failures: "Synthetic checkout failure")
    classify = Mock(side_effect=[RuntimeError("provider unavailable"), {"missing": []}])
    monkeypatch.setattr(muse, "call", classify)
    monkeypatch.setattr(context, "create_missing", lambda rows, source: 0)
    with pytest.raises(RuntimeError):
        backfill.slack_sweep()
    assert not db.kv_get("backfill_slack_through")
    backfill.slack_sweep()
    backfill.slack_sweep()
    assert classify.call_count == 2 and db.kv_get("backfill_slack_through")


def test_long_diff_lines_keep_position_and_have_a_hard_size_limit():
    from ap import finders
    header = b"diff --git a/file.txt b/file.txt\n@@ -5,1 +42,2 @@\n"
    pieces = finders._review_slices(header + b"+" + b"z" * 140000 + b"\n+end\n")
    assert max(map(len, pieces)) <= 32000
    assert sum(p.count(b"z") for p in pieces) == 140000
    assert all(b"@@ new-file line 42" in p for p in pieces[1:])


def test_missing_pr_cannot_hold_independent_work_on_resume(monkeypatch, tmp_path):
    from ap import hot, pr_activity
    monkeypatch.setitem(core.CFG, "repos", {"service": {}})
    flag = tmp_path / "PAUSED"
    flag.touch()
    monkeypatch.setattr(hot, "PAUSE_FILE", flag)
    iid = db.create_item("REVIEW", "review_prepare", "Review accounting update", "review:service#8", repo="service", pr=8)
    other = db.create_item("REPLY", "reply_draft", "Checkout issue", "slack:CFAKE:8")
    monkeypatch.setattr(pr_activity, "_read", Mock(side_effect=ConnectionError()))
    hot.resume()
    assert not flag.exists() and db.item(iid)["next_run_at"] > core.now()
    assert db.item(other)["status"] == "reply_draft"


def test_secondary_pass_uses_bounded_effort_and_reviewer_rules(monkeypatch):
    from ap import skills
    monkeypatch.setitem(core.CFG["claude"], "effort", {"fixture-model": "xhigh"})
    with claude.caller_ctx("review-correctness-slice"):
        assert claude.effort_args("fixture-model") == ["--effort", "medium"]
    assert claude.effort_args("fixture-model") == ["--effort", "xhigh"]
    assert skills.route_of("agent-ap-review-slice", None) == "review"
    assert "triggering condition" in claude.prompt_path("agent-ap-review-slice").read_text()
