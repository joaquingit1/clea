import json

import pytest

from ap import ops_work


@pytest.mark.parametrize(("condition", "expected"), [
    ("a.account = 'West Academy' AND a.active = TRUE", True),
    ("a.account = 'East Academy'", False),
    ("a.account IN ('West Academy', 'East Academy')", False),
    ("a.account = 'West Academy' OR a.active = TRUE", False),
    ("a.active = TRUE /* a.account = 'West Academy' */", False),
    ("a.active = TRUE UNION SELECT count(*) FROM records a WHERE a.account = 'West Academy'", False),
    ("1 = 1 AND 'West Academy' = 'West Academy'", False),
])
def test_only_a_mandatory_scoped_predicate_can_verify_a_check(condition, expected):
    sql = f"SELECT count(*) FROM records a WHERE {condition}"
    assert ops_work.scoped_select(sql, "West Academy") is expected


@pytest.mark.parametrize(("wrong_query", "error", "claimed", "expected"), [
    (False, False, "affected=12", True), (True, False, "affected=12", False),
    (False, True, "affected=12", False), (False, False, "affected=8", False),
])
def test_requires_matching_query_result_and_finding(tmp_path, monkeypatch, wrong_query, error, claimed, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / ".claude/projects/example"
    project.mkdir(parents=True)
    sql = "SELECT count(*) FROM records WHERE account = 'West Academy'"
    tool = "mcp__warehouse__execute_query"
    use = {"type": "tool_use", "id": "run-1", "name": tool, "input": {"sql": sql.replace("West", "East") if wrong_query else sql}}
    result = {"type": "tool_result", "tool_use_id": "run-1", "is_error": error, "content": [{"type": "text", "text": "affected=12"}]}
    (project / "session-1.jsonl").write_text("\n".join(json.dumps({"message": {"content": [part]}}) for part in [use, result]))
    obs = [{"sql": sql, "scope": "West Academy", "result_excerpt": claimed, "finding": "12 affected"}]
    assert bool(ops_work.matched_reads("session-1", obs, ["12 affected"], ["West Academy"])) is expected
    assert not ops_work.matched_reads("session-1", obs, ["12 affected", "unexpected extra finding"], ["West Academy"])


def test_mixed_legacy_dossier_preserves_existing_ownership():
    item = {"data": {"dossier": {"problem_kind": "feature", "in_fence": True},
                     "reply_opus": {"ops_request": True, "checks": ["check the warehouse for duplicate rows"]}}}
    assert ops_work.needed(ops_work.legacy_dossier(item))
    item["data"]["dossier"]["in_fence"] = False
    assert not ops_work.needed(ops_work.legacy_dossier(item))


def test_interruption_resumes_only_its_own_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    checkout = tmp_path / "shared"
    run1 = "a" * 32
    run2 = "b" * 32
    flag, sid = ops_work.session_args(run1)
    assert flag == "--session-id"
    transcripts = tmp_path / ".claude/projects" / str(checkout.resolve()).replace("/", "-")
    transcripts.mkdir(parents=True)
    (transcripts / f"{sid}.jsonl").write_text("{}\n")
    assert ops_work.session_args(run1) == ["--resume", sid]
    flag, new_sid = ops_work.session_args(run2)
    assert flag == "--session-id" and new_sid != sid


def test_connector_metadata_is_not_evidence():
    response = {"query_ran": True, "query_id": "abc", "rows": [[7]], "row_count": 1}
    assert "abc" not in ops_work.result_data(json.dumps(response))
    assert "[7]" in ops_work.result_data(json.dumps(response))
    for invalid in ({"query_ran": False}, {"truncated": True}, {"freshness_status": "stale"}):
        assert not ops_work.result_data(json.dumps({**response, **invalid}))


@pytest.mark.parametrize("second_failed", [False, True])
def test_latest_execution_replaces_earlier_observation(tmp_path, monkeypatch, second_failed):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / ".claude/projects/example"
    project.mkdir(parents=True)
    query = "SELECT count(*) FROM records WHERE account = 'West Academy'"
    messages = []
    for ident, count in (("first", 0), ("second", 3)):
        messages += [{"type": "tool_use", "id": ident, "name": "mcp__warehouse__execute_query", "input": {"sql": query}},
                     {"type": "tool_result", "tool_use_id": ident, "is_error": ident == "second" and second_failed,
                      "content": json.dumps({"query_ran": True, "rows": [[count]]})}]
    (project / "one-run.jsonl").write_text("\n".join(json.dumps({"message": {"content": [p]}}) for p in messages))
    observation = {"finding": "No rows remain", "sql": query, "scope": "West Academy", "result_excerpt": "[0]"}
    assert not ops_work.matched_reads("one-run", [observation], [observation["finding"]], ["West Academy"])


@pytest.mark.parametrize(("indexes", "targets"), [([0], [0, 1]), ([0, 1], [0])])
def test_confirmation_needs_all_observations_and_original_postconditions(monkeypatch, indexes, targets):
    item = {"id": 1, "title": "Repair both records", "data": {"ops_confirming": True, "ops_read_retry": "retry",
                                                              "ops_preconditions": ["Check the other record"]}}
    writes = []
    monkeypatch.setattr(ops_work.db, "update_item", lambda *args, **kwargs: writes.append(kwargs))
    ops_work._finish(item, {}, {"outcome": "already_correct", "finding": "both fixed", "checks": ["Clear", "Clear"],
                                "observations": [{"postconditions": targets}, {"postconditions": targets}],
                                "remaining": "", "_verified_indexes": indexes, "_data_reads": ["warehouse"] if len(indexes) == 2 else []})
    assert writes[-1]["status"] == "blocked"
