"""Local, content-free decision records. Join integer references to local events, cases and calls."""
from contextvars import ContextVar
import sqlite3

from . import db
from .core import log, now

RETENTION_DAYS = 30
# Keep active stage tokens valid when this module is hot-reloaded.
active_case = globals().get("active_case") or ContextVar("clea_active_case", default=None)


def decision(action, reason, *, event=None, item=None, call=None, count=1):
    try:
        db.x("INSERT INTO decision_log(at,action,reason,event_id,item_id,call_id,n) VALUES(?,?,?,?,?,?,?)",
             now(), action, reason, event, item, call, count)
    except sqlite3.Error as exc:
        log("decision log unavailable", error=type(exc).__name__)


def prune():
    db.x("DELETE FROM decision_log WHERE at < ?", now() - RETENTION_DAYS * 86400)


def recent(limit=40, item=None):
    where = "WHERE d.item_id=?" if item is not None else ""
    args = [item] if item is not None else []
    return [dict(row) for row in db.q(f"SELECT d.*,c.lane,c.in_tok,c.out_tok,c.usd,c.dur_s FROM decision_log d "
                                      f"LEFT JOIN calls c ON c.id=d.call_id {where} ORDER BY d.id DESC LIMIT ?",
                                      *args, max(1, min(int(limit), 500)))]


def spend(hours):
    """Completed dispatches, provider estimates and input counts, including unknown usage on failed calls."""
    return [dict(row) for row in db.q(
        "SELECT tier,lane,count(*) calls,round(sum(usd),3) estimated_usd,sum(in_tok) input_including_cache,"
        "sum(out_tok) output,sum(u.cache_read) cache_read,sum(u.cache_write) cache_write,"
        "sum(u.uncached_input) uncached_input,count(u.call_id) calls_with_breakdown,"
        "sum(CASE WHEN c.ok=0 AND c.in_tok=0 AND c.out_tok=0 AND c.usd=0 THEN 1 ELSE 0 END) failed_without_usage "
        "FROM calls c LEFT JOIN model_usage u ON u.call_id=c.id WHERE c.at>=? GROUP BY tier,lane "
        "ORDER BY sum(usd) DESC,count(*) DESC", now() - hours * 3600)]
