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
    assert bool(ops_work.successful_reads("session-1", obs, ["12 affected"], ["West Academy"])) is expected
    assert not ops_work.successful_reads("session-1", obs, ["12 affected", "unexpected extra finding"], ["West Academy"])


def test_mixed_legacy_dossier_preserves_existing_ownership():
    item = {"data": {"dossier": {"problem_kind": "feature", "in_fence": True},
                     "reply_opus": {"ops_request": True, "checks": ["check the warehouse for duplicate rows"]}}}
    assert ops_work.needed(ops_work.legacy_dossier(item))
    item["data"]["dossier"]["in_fence"] = False
    assert not ops_work.needed(ops_work.legacy_dossier(item))
