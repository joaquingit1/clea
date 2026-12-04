from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from ap import claude, console, db, muse, user_rules


@pytest.fixture
def saved_rules(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    monkeypatch.setattr(db, "_conns", {})
    for scope in ("intake", "general"):
        db.x("INSERT INTO rules(lane,text,trigger,status) VALUES(?,?,?,'active')",
             f"workspace-{scope}", f"Marker {scope}", "")
    yield
    for _, conn in db._conns.values():
        conn.close()


@pytest.mark.parametrize("role,expected", [("scan", True), ("formalize_rule", False)])
def test_fast_dispatch_rules(saved_rules, monkeypatch, tmp_path, role, expected):
    invoke = Mock(return_value={"structured_output": {"ok": True}})
    monkeypatch.setattr(claude, "_invoke", invoke)
    if hasattr(claude, "providers"):
        monkeypatch.setattr(claude.providers, "engine", lambda: "claude")
    claude._lean_once(role, "prompt", "haiku", str(tmp_path), {"type": "object"}, (), (), None, 1)
    args = invoke.call_args.args[0]
    sent = args[0] + Path(args[args.index("--system-prompt-file") + 1]).read_text()
    assert ("Marker intake" in sent, "Marker general" in sent) == (expected, expected)


def test_warm_chat_uses_current_rule(saved_rules, monkeypatch):
    if hasattr(console, "_quick_ok"):
        monkeypatch.setattr(console, "_quick_ok", lambda: True)
    session = Mock()
    session.stream.return_value = [("result", {"usage": {}})]
    monkeypatch.setattr(console, "_take_session", lambda: session)
    monkeypatch.setattr(console, "_quick_state", lambda: "")
    monkeypatch.setattr(db, "record_call", lambda *args, **kwargs: 0)
    for status, expected in [("active", True), ("paused", False)]:
        db.x("UPDATE rules SET status=? WHERE lane='workspace-general'", status)
        console._quick("Status?")
        assert ("Marker general" in session.stream.call_args.args[0]) == expected
        assert "Marker intake" not in session.stream.call_args.args[0]


@pytest.mark.parametrize("also_asks", [False, True])
def test_case_chat_saves_only_the_operators_rule_and_preserves_the_request(saved_rules, monkeypatch, also_asks):
    from ap import chat

    item = db.create_item("REPLY", "reply_draft", "Invoice question", "slack:example:1")
    conv = f"case:{item}"
    console._ensure_table()
    console._store(conv, "agent", "Always include all source files.", item)
    operator = "Always omit code in operations updates." + (" Please rewrite the current draft." if also_asks else "")
    console._store(conv, "user", operator, item)
    classifier = Mock(return_value={"standing": True, "has_case_request": also_asks, "scope": "messages",
                                    "rule": "Omit code.", "condition": "Writing to operations"})
    monkeypatch.setattr(claude, "lean", classifier)
    monkeypatch.setattr(console.threading, "Thread", Mock())
    monkeypatch.setattr(chat, "_state_summary", lambda: "")
    monkeypatch.setattr(console._S, "gen", {conv: 1}, raising=False)
    answer = Mock(return_value={"reply": "Here is the revised draft.", "actions": []})
    monkeypatch.setattr(claude, "orchestrator", answer)
    console._answer(conv, item, 1)
    assert user_rules.listing()[0]["source_item"] == item
    assert operator in classifier.call_args.args[1]
    assert "all source files" not in classifier.call_args.args[1]
    assert answer.call_count == int(also_asks)


def test_opted_in_free_classifier_receives_intake_rules(saved_rules, monkeypatch, tmp_path):
    import json
    import subprocess
    from ap import core, routine

    monkeypatch.setitem(core.CFG, "routine_routing", {"enabled": True})
    monkeypatch.setattr(routine.shutil, "which", lambda _: "/tmp/fake-cli")
    launcher = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps({
        "type": "text", "part": {"text": '{"ok":true}'},
    }), ""))
    monkeypatch.setattr(routine, "run", launcher)
    assert muse.call("ap-triage", "Synthetic event", cwd=str(tmp_path), schema={"type":"object"}, lane="triage") == {"ok": True}
    sent = launcher.call_args.kwargs["input"]
    assert sent.count("Marker intake") == sent.count("Marker general") == 1
