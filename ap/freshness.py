"""Engineering intake uses the source's activity date, independent of the worker's own updates."""
import datetime as dt
import re
import subprocess

from . import db, site
from .core import CFG, now

WEEK = 7 * 86400


def timestamp(value):
    if not value:
        return 0
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return 0


def recent(value):
    return max(now() - WEEK, site.intake_since()) <= timestamp(value) <= now() + 300


def source_time(it, include_parent=True):
    d = it["data"]
    stamps = [timestamp(d.get(k)) for k in ("ts", "last_ts", "source_updated_at", "review_request_ts", "promise_ts")]
    stamps.extend(timestamp(u.get("ts")) for u in d.get("updates") or [] if isinstance(u, dict))
    if it.get("repo") and it.get("pr"):
        key = f"pr_date_retry:{it['repo']}#{it['pr']}"
        retry = db.kv_get(key)
        if retry:
            if retry > now():
                raise SourceUnavailable("GitHub activity unavailable")
            from . import pr_activity
            db.kv_set(key, now() + 900)
            try:
                pr_activity.qualify(it["repo"], [{"number": it["pr"]}])
            except Exception as exc:
                raise SourceUnavailable("GitHub activity unavailable") from exc
        activity = db.kv_get(f"pr_activity:{it['repo']}#{it['pr']}")
        if activity is not None:
            # GitHub's updatedAt includes our own bot review commands and base synchronizations.
            stamps = [timestamp(d.get(k)) for k in ("ts", "last_ts", "review_request_ts", "promise_ts")]
            stamps.extend(timestamp(u.get("ts")) for u in d.get("updates") or [] if isinstance(u, dict))
            stamps.append(activity["activity"] or 1)
        else:
            pr = db.q1("SELECT json_extract(data,'$.updatedAt') t FROM prs WHERE repo=? AND number=?", it["repo"], it["pr"])
            stamps.append(timestamp(pr["t"]) if pr else 0)
            stamps.append(timestamp(db.kv_get(f"pr_source_at:{it['repo']}#{it['pr']}")))
    if d.get("scan") and not d.get("source_updated_at") and db.is_live():
        # Older scanner cases only recorded when the bot found the code. Its file date is the source.
        from . import scan
        row = db.q1("SELECT repo,path FROM scan_findings WHERE id=?", d["scan"])
        if row:
            try:
                stamps.append(scan.source_date(row["repo"], row["path"]))
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                raise SourceUnavailable("Scan source unavailable") from exc
    if d.get("source_event"):
        ev = db.q1("SELECT ts FROM events WHERE id=?", d["source_event"])
        stamps.append(timestamp(ev["ts"]) if ev else 0)
    if it.get("id"):
        ev = db.q1("SELECT MAX(CAST(ts AS REAL)) t FROM events WHERE item_id=?", it["id"])
        stamps.append(timestamp(ev["t"]) if ev else 0)
    if d.get("source") == "granola":
        date = re.search(r"\((\d{4}-\d{2}-\d{2})\)", d.get("text") or "")
        stamps.append(timestamp(date[1]) if date else 0)
    if include_parent and d.get("parent") and not max(stamps):
        parent = db.item(d["parent"])
        if parent:
            return source_time(parent, include_parent=False)
    return max(stamps) or it["created_at"]


class SourceUnavailable(RuntimeError):
    pass


def expire(it):
    try:
        source = source_time(it)
    except SourceUnavailable:
        db.update_item(it["id"], next_run_in=900)
        return True
    if recent(source):
        return False
    with db.tx():
        current = db.item(it["id"])
        if not current or current["status"] in db.TERMINAL or recent(source_time(current)):
            return False
        reason = site.t("Source activity is older than seven days", "La última actividad de origen supera siete días")
        for row in db.q("SELECT id FROM artifacts WHERE item_id=? AND kind='approval' AND outcome IS NULL", it["id"]):
            db.set_artifact_outcome(row["id"], "superseded", {"why": reason})
        db.update_item(it["id"], status="expired", note=reason, data={"needs_you": False, "reply_text": None})
        from . import audit
        audit.decision("intake", "source_older_than_week", item=it["id"])
    return True


def eligible_dispatch(item_id):
    """Check again after a slot becomes available. Nested calls inherit their case."""
    from . import audit
    from .core import VAR
    if (VAR / "PAUSED").exists():
        raise DispatchDeferred("Worker paused")
    iid = item_id or audit.active_case.get()
    if iid:
        it = db.item(iid)
        if it and audit.active_case.get() == iid and it["status"] in db.TERMINAL:
            raise DispatchDeferred("Case is closed")
        if it and audit.active_case.get() == iid and not recent(source_time(it)):
            raise DispatchDeferred("Source activity is older than seven days")
    return iid


class DispatchDeferred(RuntimeError):
    pass


def reconcile():
    from . import audit
    audit.prune()
    for r in db.q(f"SELECT id FROM items WHERE status NOT IN {db.TERMINAL} AND claimed_by IS NULL"):
        expire(db.item(r["id"]))
    retire_old_events()


def retire_old_events():
    from . import audit
    rows = db.conn().execute("UPDATE events SET triaged=1 WHERE triaged=0 AND source LIKE 'slack-%' "
                             "AND CAST(ts AS REAL)<?", (now() - WEEK,)).rowcount
    if rows:
        audit.decision("skip", "stale_slack_events", count=rows)


def refresh_pr_dates():
    """Resolve legacy PR cases in bounded read-only batches before resuming after a pause."""
    from . import pr_activity
    for repo in CFG["repos"]:
        numbers = [r["n"] for r in db.q(f"SELECT DISTINCT pr n FROM items WHERE repo=? AND pr>0 AND status NOT IN {db.TERMINAL} "
                                          "UNION SELECT number n FROM prs WHERE repo=? AND own=1", repo, repo)]
        try:
            dates = pr_activity.qualify(repo, [{"number": n} for n in numbers])
        except Exception:
            for n in numbers:
                db.kv_set(f"pr_date_retry:{repo}#{n}", now() + 900)
            continue
        for n, activity in dates.items():
            if not recent(activity):
                db.x("UPDATE prs SET own=3 WHERE repo=? AND number=? AND own=1", repo, n)
