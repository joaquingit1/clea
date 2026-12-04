"""Optional text-only OpenCode classifier. One attempt before the install's normal provider."""
import json
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import audit, db, freshness
from .core import CFG, check_schema, extract_json, run

LANES = frozenset(("triage", "context", "prioritize"))
MODEL = "opencode/deepseek-v4.1-flash-free"
_slot = threading.BoundedSemaphore(1)


def call(agent, prompt, schema, lane, item_id, timeout):
    """None means use the configured provider. A busy or unavailable free CLI never queues foreground work."""
    cfg = CFG.get("routine_routing") or {}
    if not cfg.get("enabled") or lane not in LANES or not schema:
        return None
    if db.kv_get("routine_backoff_until", 0) > time.time() or not shutil.which("opencode"):
        return None
    if not _slot.acquire(blocking=False):
        return None
    started = time.monotonic()
    try:
        from . import claude, muse
        item_id = freshness.eligible_dispatch(item_id)
        path = claude.prompt_path(f"agent-{agent}")
        instructions = claude.render(path.read_text().split("---", 2)[-1]) if path.is_file() else ""
        if rules := muse.rules_pack(lane):
            instructions += f"\n\n## Rules for this lane (apply when their condition matches)\n{rules}"
        message = f"{instructions}\n\n{prompt}\n\nReturn only JSON matching:\n{json.dumps(schema)}"
        with tempfile.TemporaryDirectory(prefix="clea-classify-") as workspace:
            settings = {"agent": {"classifier": {"description": "Classify supplied text", "mode": "primary",
                                                  "permission": {"*": "deny"}}}, "permission": {"*": "deny"},
                        "share": "disabled"}
            config_path = Path(workspace) / "opencode.json"
            config_path.write_text(json.dumps(settings))
            options = {"OPENCODE_CONFIG": str(config_path), "OPENCODE_CONFIG_DIR": workspace,
                       "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1", "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
                       "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_SHARE": "1"}
            result = run(["opencode", "run", "--standalone", "--archived", "--agent", "classifier", "--model", MODEL,
                          "--format", "json"], input=message, cwd=workspace, extra_env=options,
                         timeout=min(timeout or 60, 60))
        words, inputs, outputs = [], 0, 0
        for line in result.stdout.splitlines():
            if not line.startswith("{"):
                continue
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("part", {}), dict):
                raise ValueError("Invalid classifier event")
            part = event.get("part", {})
            if event.get("type") == "text":
                if not isinstance(part.get("text"), str):
                    raise ValueError("Invalid classifier text")
                words.append(part["text"])
            elif event.get("type") == "step_finish":
                usage = part.get("tokens") or {}
                if not isinstance(usage, dict) or any(type(usage.get(k, 0)) is not int for k in ("input", "output", "reasoning")):
                    raise ValueError("Invalid classifier usage")
                inputs += usage.get("input", 0)
                outputs += usage.get("output", 0) + usage.get("reasoning", 0)
        answer = extract_json("\n".join(words)) if words else None
        valid = result.returncode == 0 and answer is not None and not check_schema(answer, schema)
        db.record_call("muse", lane, item_id, valid, time.monotonic()-started, 0, inputs, outputs, MODEL)
        if valid:
            return answer
    except freshness.DispatchDeferred:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        db.record_call("muse", lane, item_id, False, time.monotonic()-started, 0, 0, 0, "classifier unavailable")
    finally:
        _slot.release()
    db.kv_set("routine_backoff_until", int(time.time()) + 300)
    audit.decision("route", "free_provider_fallback", item=item_id)
    return None
