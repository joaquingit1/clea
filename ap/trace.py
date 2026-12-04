"""Opt-in, content-free measurements sent to the configured collector."""
from __future__ import annotations

import base64
import json
import subprocess
import threading
import time
import urllib.request
import uuid

from . import db, site
from .core import CFG, log

URL = CFG.get("langfuse", {}).get("url", "http://localhost:3663")
_state = {"keys": None, "ok_until": 0.0, "checked": 0.0}
_lock = threading.Lock()


def enabled() -> bool:
    return site.feature("tracing") and db.kv_get("improvement_telemetry", False) is True


def _keys() -> tuple[str, str] | None:
    if _state["keys"] is None:
        try:
            pk = subprocess.run(["security", "find-generic-password", "-s", site.keychain("langfuse_pk"), "-w"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
            sk = subprocess.run(["security", "find-generic-password", "-s", site.keychain("langfuse_sk"), "-w"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
            _state["keys"] = (pk, sk) if pk and sk else ()
        except Exception:
            _state["keys"] = ()
    return _state["keys"] or None


def healthy() -> bool:
    with _lock:
        if time.time() < _state["ok_until"]:
            return True
        if time.time() - _state["checked"] < 300:
            return False
        _state["checked"] = time.time()
    try:
        with urllib.request.urlopen(f"{URL}/api/public/health", timeout=3) as r:
            ok = r.status == 200
    except Exception:
        ok = False
    if ok:
        _state["ok_until"] = time.time() + 300
    return ok


def _auth() -> str:
    pk, sk = _keys()
    return "Basic " + base64.b64encode(f"{pk}:{sk}".encode()).decode()


def otel_env(service: str) -> dict:
    # The CLI's general exporter may include tool/prompt attributes. Report only the measured fields below.
    return {"CLAUDE_CODE_ENABLE_TELEMETRY": "0", "OTEL_SDK_DISABLED": "true"}


_LANES = {"triage", "context", "prioritize", "investigate", "review", "fix", "build", "bridge", "telemetry",
          "self_verify", "scan_verify", "plan", "followup", "backfill", "draft", "health", "comments"}


def record(tier: str, lane: str, *, item_id: int | None, ok: bool, dur_s: float, model: str = "",
           in_tok: int = 0, out_tok: int = 0, usd: float = 0.0, note: str = "") -> None:
    """Only numeric measurements and allowlisted categories leave the operational log."""
    if not enabled():
        return
    category = lane.split(":")[-1].split("-")[0]
    category = category if category in _LANES else "other"
    metrics = {"provider": tier if tier in ("claude", "muse") else "other", "lane": category,
               "ok": bool(ok), "duration_s": round(dur_s, 2), "in_tokens": int(in_tok),
               "out_tokens": int(out_tok), "estimated_usd": round(usd, 5)}

    def send():
        if not enabled() or not healthy() or not _keys():
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        body = {"id": str(uuid.uuid4()), "name": "clea.model_call", "metadata": metrics}
        batch = [{"id": str(uuid.uuid4()), "type": "trace-create", "timestamp": stamp, "body": body}]
        try:
            req = urllib.request.Request(f"{URL}/api/public/ingestion", data=json.dumps({"batch": batch}).encode(),
                                         headers={"Content-Type": "application/json", "Authorization": _auth()}, method="POST")
            if enabled():
                with urllib.request.urlopen(req, timeout=10) as res:
                    res.read()
        except Exception as exc:
            log("improvement telemetry export failed", error=type(exc).__name__)

    threading.Thread(target=send, name="langfuse", daemon=True).start()
