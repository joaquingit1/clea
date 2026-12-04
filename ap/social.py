"""Debounced, approval-only conversational replies. No work case until somebody actually needs an answer."""
from __future__ import annotations

import re

from . import approvals, claude, db, prefilter, site, slack, user_rules
from .core import CFG, VAR, log, now

DECISION = {"type": "object", "required": ["awaiting", "draft"], "additionalProperties": False,
            "properties": {"awaiting": {"type": "boolean"}, "draft": {"type": "string"}}}
SMALL_TALK = re.compile(r"\b(?:free for (?:lunch|coffee|a chat)|are you (?:free|around)|do you have a minute|"
                        r"up for (?:coffee|lunch)|est[aá]s (?:libre|por ah[ií])|ten[eé]s un (?:minuto|segundo))\b", re.I)


def _ensure():
    db.x("""CREATE TABLE IF NOT EXISTS social_queue (
        thread_key TEXT PRIMARY KEY, channel TEXT NOT NULL, root TEXT NOT NULL, ts TEXT NOT NULL, due INTEGER NOT NULL,
        lease INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0)""")


def enabled() -> bool:
    return db.kv_get("social_drafts_enabled", True) is True


def configure(value: bool) -> bool:
    if type(value) is not bool:
        raise ValueError(site.t("Choose on or off", "Elegí activar o desactivar"))
    _ensure()
    with db.tx():
        db.kv_set("social_drafts_enabled", value)
        if not value:
            db.x("DELETE FROM social_queue")
            for row in db.q("""SELECT id FROM items WHERE kind='REPLY' AND status IN ('awaiting_approval','reply_draft')
                                AND json_extract(data,'$.social_reply')=1"""):
                retire(db.item(row["id"]))
    return value


def intercept(ch, m, extra):
    """Only directed human conversation. Empty pings, receipts, channels at large and real work keep their existing paths."""
    from . import ingest
    dm = ch.startswith("D")
    text = m.get("text") or ""
    if not ingest._aimed(ch, m, extra) or m.get("bot_id") or m.get("files") or prefilter.media_urls(m):
        return False
    noise = prefilter.from_message(m, CFG["self_user_id"])
    if noise == "greeting" and "?" in text and prefilter.conversational(text):
        noise = "conversation"
    if noise not in (None, "conversation") or prefilter.fast_work(text):
        return False
    if not (noise == "conversation" or SMALL_TALK.search(text)):
        return False
    if enabled() and float(m["ts"]) > now() - 86400:
        root = "" if dm else (m.get("thread_ts") or slack.resolve_root(ch, m["ts"]) or m["ts"])
        key = f"slack:{ch}:{root or 'dm'}"
        current = db.open_item_for_thread(key)
        if not current or current["data"].get("social_reply"):
            _ensure()
            with db.tx():
                if enabled():
                    db.x("""INSERT INTO social_queue(thread_key,channel,root,ts,due) VALUES(?,?,?,?,?)
                            ON CONFLICT(thread_key) DO UPDATE SET ts=excluded.ts,due=excluded.due,lease=0,attempts=0
                            WHERE CAST(excluded.ts AS REAL)>CAST(social_queue.ts AS REAL)""", key, ch, root, m["ts"], now() + 60)
            if root:
                ingest.watch_thread(ch, root, m["ts"])
    return True


def invalidate(ch, m):
    key = f"slack:{ch}:{'dm' if ch.startswith('D') else m.get('thread_ts') or m['ts']}"
    it = db.open_item_for_thread(key)
    if it and it["data"].get("social_reply") and float(m["ts"]) > float(it["data"].get("last_ts") or 0):
        retire(it)


def messages(ch, root, *, fresh=False):
    rows = slack.replies(ch, root, fresh=fresh) if root else slack.history(ch, str(now() - 86400), pages=1, fresh=fresh)
    return sorted((m for m in rows if slack.is_human(m) and m.get("user")), key=lambda m: float(m["ts"]))[-8:]


def current(ch, root, ts):
    if not enabled() or float(ts) <= now() - 86400:
        return False
    rows = messages(ch, root, fresh=True)
    return bool(rows and rows[-1]["ts"] == ts and rows[-1]["user"] != CFG["self_user_id"])


def _decide(rows, dm, revision=""):
    thread = "\n".join(("YOU" if m["user"] == CFG["self_user_id"] else m["user"]) + ": " + (m.get("text") or "")[:350] for m in rows)
    setting = "Private one-to-one DM addressed to YOU" if dm else "Channel thread; require an ask directed at YOU"
    return claude.lean("social_reply", f"{setting}. Your Slack id: {CFG['self_user_id']}\nStyle:\n{claude.style_text()[:1200]}\n"
                       f"Workspace preferences:\n{user_rules.pack('social_reply')}\nThread:\n{thread}\nOperator edit: {revision[:500]}",
                       model="haiku", tools=(), cwd=str(VAR), schema=DECISION, timeout=45)


def retire(it):
    for a in db.q("SELECT id FROM artifacts WHERE item_id=? AND kind='approval' AND outcome IS NULL", it["id"]):
        db.set_artifact_outcome(a["id"], "superseded")
    db.update_item(it["id"], status="dropped", data={"needs_you": False, "reply_text": None, "reply_disposition": "no_action"})


def _draft(job, revision=""):
    from . import ingest
    ch, root, ts, key = (job[k] for k in ("channel", "root", "ts", "thread_key"))
    if not enabled() or float(ts) <= now() - 86400:
        return
    rows = messages(ch, root)
    if not rows or rows[-1]["ts"] != ts or rows[-1]["user"] == CFG["self_user_id"]:
        return
    it = ingest.reply_case(key, not root)
    if it and it["status"] not in db.TERMINAL and not it["data"].get("social_reply"):
        return
    out = _decide(rows, not root, revision)
    draft = (out.get("draft") or "").strip()
    if site.ASSISTANT.search(draft):
        draft = ""  # a conversational decision never buys a second call for a rewrite
    if not current(ch, root, ts):
        return
    with db.tx():
        if not enabled() or (not revision and not db.q1("SELECT 1 FROM social_queue WHERE thread_key=? AND ts=?", key, ts)):
            return
        it = ingest.reply_case(key, not root)
        if it and it["status"] not in db.TERMINAL and not it["data"].get("social_reply"):
            return
        if out.get("awaiting") is not True or not draft or len(draft) > 500:
            log("conversational draft abstained")
            if it and it["data"].get("social_reply") and it["status"] not in db.TERMINAL:
                retire(it)
            return
        title = site.t("Conversational reply", "Respuesta conversacional")
        data = {"social_reply": True, "channel": ch, "thread_ts": root or None, "ts": ts, "last_ts": ts, "dm": not root,
                "text": rows[-1].get("text", ""), "author": rows[-1]["user"], "drafted_at": float(ts), "revision": None,
                "reply_text": draft, "gist": title, "explain_tried": True, "after_approval": "done"}
        if it:
            iid = it["id"]
            for a in db.q("SELECT id FROM artifacts WHERE item_id=? AND kind='approval' AND outcome IS NULL", iid):
                db.set_artifact_outcome(a["id"], "superseded")
            db.update_item(iid, status="awaiting_approval", data=data)
        else:
            iid = db.create_item("REPLY", "awaiting_approval", title, key, data=data)
        if db.item(iid)["status"] != "awaiting_approval":
            return
        payload = {"channel": ch, "thread_ts": root or None, "text": draft, "social_source_ts": ts}
        approvals.request(iid, "slack_send", payload, "reply_draft", console_only=True)
        db.x("UPDATE events SET item_id=? WHERE key=?", iid, f"slack:{ch}:{ts}")


def drain():
    _ensure()
    with db.tx():
        for row in db.q("""SELECT id FROM items WHERE kind='REPLY' AND status='awaiting_approval'
                            AND json_extract(data,'$.social_reply')=1 AND updated_at<?""", now() - 86400):
            retire(db.item(row["id"]))
        # A lost worker may already have called Haiku. Never buy the same turn twice.
        db.x("DELETE FROM social_queue WHERE attempts>0 AND lease<=?", now())
        job = db.q1("SELECT * FROM social_queue WHERE due<=? AND attempts=0 ORDER BY due LIMIT 1", now())
        if not job:
            return
        db.x("UPDATE social_queue SET lease=?,attempts=attempts+1 WHERE thread_key=?", now() + 150, job["thread_key"])
    try:
        _draft(job)
    except Exception as e:
        log("conversational draft unavailable", error=type(e).__name__)
    db.x("DELETE FROM social_queue WHERE thread_key=? AND ts=?", job["thread_key"], job["ts"])



def revise(it):
    d = it["data"]
    if enabled() and d.get("revision") and current(d["channel"], d.get("thread_ts"), d["last_ts"]):
        _draft({"channel": d["channel"], "root": d.get("thread_ts"), "ts": d["last_ts"], "thread_key": it["thread_key"]}, d["revision"])
    if db.item(it["id"])["status"] == "reply_draft":
        retire(it)
