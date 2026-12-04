"""Qualify GitHub activity before opening, reviving, or spending on a PR."""
import datetime as dt
import json
import re

from . import db, freshness, gh, prefilter, site
from .core import CFG, now, run

ACTIVITY_VERSION = 2

BOT_COMMAND = re.compile(
    r"@(?:coderabbitai|dependabot|renovate(?:\[bot\])?)\s+"
    r"(?:review|full review|re-review|pause|resume|resolve|rebase|recreate|retry)[.!]?\s*(?:<!--.*?-->\s*)?",
    re.I | re.S,
)
FIELDS = {
    "timelineItems": ("first:50", "itemTypes:[ISSUE_COMMENT,PULL_REQUEST_REVIEW,REVIEW_REQUESTED_EVENT,REOPENED_EVENT,READY_FOR_REVIEW_EVENT]",
                      "__typename ... on IssueComment{createdAt body author{__typename login}} "
                      "... on PullRequestReview{id state submittedAt body author{__typename login}} "
                      "... on ReviewRequestedEvent{createdAt actor{__typename login}} "
                      "... on ReopenedEvent{createdAt actor{__typename login}} "
                      "... on ReadyForReviewEvent{createdAt actor{__typename login}}"),
    "commits": ("last:30", "", "commit{authoredDate committedDate parents{totalCount} author{name user{login}}}"),
}


def _connection(name, cursor=None):
    limit, args, nodes = FIELDS[name]
    params = [limit]
    if args:
        params.extend([args, "since:" + json.dumps(dt.datetime.fromtimestamp(now() - freshness.WEEK, dt.timezone.utc).isoformat())])
    if cursor:
        params.append(("before:" if name == "commits" else "after:") + json.dumps(cursor))
    return f"{name}({','.join(params)}){{pageInfo{{startCursor endCursor hasPreviousPage hasNextPage}} nodes{{{nodes}}}}}"


def _read(repo, projections):
    fields = " ".join(f"p{n}:pullRequest(number:{int(n)}){{{projection}}}" for n, projection in projections.items())
    query = "query{repository(owner:%s,name:%s){%s}}" % (json.dumps(site.repo_org(repo)), json.dumps(site.repo_name(repo)), fields)
    return _query(query)["repository"]


def _query(query):
    result = run(["gh", "api", "graphql", "-f", "query=" + query], timeout=40)
    if result.returncode:
        raise RuntimeError(f"GitHub activity query failed: {result.stderr[-180:]}")
    data = json.loads(result.stdout)
    if data.get("errors") or not data.get("data"):
        raise RuntimeError("GitHub returned incomplete activity")
    return data["data"]


def _human_when(node):
    actor = node.get("actor") or node.get("author") or {}
    if actor.get("__typename") != "User" or BOT_COMMAND.fullmatch((node.get("body") or "").strip()):
        return 0
    if "body" in node and node.get("state") not in ("APPROVED", "CHANGES_REQUESTED"):
        body = (node.get("body") or "").strip()
        if not body or prefilter.noise_reason(body):
            return 0
    return freshness.timestamp(node.get("submittedAt") or node.get("createdAt") or node.get("updatedAt"))


def _latest(nodes, name, posted=()):
    if name == "timelineItems":
        dates = [_human_when(x) for x in nodes if x.get("id") not in posted]
    else:
        dates = []
        for node in nodes:
            c = node["commit"]
            author = c.get("author") or {}
            login = (author.get("user") or {}).get("login") or author.get("name") or ""
            if c["parents"]["totalCount"] < 2 and not re.search(r"\[bot\]$|^(?:dependabot|renovate|github-actions)$", login, re.I):
                dates.append(freshness.timestamp(c["authoredDate"]))
    return max(dates, default=0)


def _activity(repo, number, pr):
    latest = freshness.timestamp(pr["createdAt"])
    if not freshness.recent(pr["updatedAt"]) or freshness.recent(latest):
        return latest if freshness.recent(latest) else freshness.timestamp(pr["updatedAt"])
    # Our reviews are posted under the user's GitHub identity. Match exact server IDs so their manual reviews count.
    posted = {str(value) for row in db.q(
        "SELECT json_extract(content,'$.result.id'),json_extract(content,'$.result.node_id') FROM artifacts "
        "WHERE kind='posted_review' AND ref=? AND json_valid(content)", f"{repo}#{number}") for value in row if value}
    for name in FIELDS:
        page = pr[name]
        while True:
            nodes = page["nodes"]
            latest = max(latest, _latest(nodes, name, posted))
            info = page["pageInfo"]
            if name == "commits":
                more = info["hasPreviousPage"] and any(freshness.recent(n["commit"]["committedDate"]) for n in nodes)
                cursor = info["startCursor"]
            else:
                more = info["hasNextPage"]
                cursor = info["endCursor"]
            if not more:
                break
            page = _read(repo, {number: _connection(name, cursor)})[f"p{number}"][name]
    if not freshness.recent(latest):
        # Query only recent inline review activity instead of expanding all historical review threads.
        since = dt.datetime.fromtimestamp(now() - freshness.WEEK, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        comments = gh.api(f"repos/{site.slug(repo)}/pulls/{number}/comments?since={since}&per_page=100", paginate=True) or []
        for c in comments:
            if str(c.get("pull_request_review_id")) in posted and not c.get("in_reply_to_id"):
                continue
            actor = c.get("user") or {}
            latest = max(latest, _human_when({"author": {"__typename": actor.get("type")}, "body": c.get("body"),
                                              "createdAt": c.get("created_at")}))
    return latest


def qualify(repo, pulls):
    """One cached, authoritative date per PR. A GitHub updatedAt change invalidates the cache."""
    # Resume has only case numbers. Read version stamps first so a warm cache never expands old histories.
    unknown = sorted({p["number"] for p in pulls if not p.get("updatedAt")})
    unavailable = []
    if unknown:
        pulls = [p for p in pulls if p.get("updatedAt")]
        for start in range(0, len(unknown), 30):
            batch = unknown[start:start+30]
            versions = _read(repo, dict.fromkeys(batch, "createdAt updatedAt"))
            for n in batch:
                stamp = versions[f"p{n}"]
                if stamp is None:
                    unavailable.append(n)
                    continue
                pulls.append({"number": n, **stamp})
    result, missing = {}, []
    for p in pulls:
        n = p["number"]
        key = f"pr_activity:{repo}#{n}"
        cached = db.kv_get(key) or {}
        updated = p.get("updatedAt")
        if updated and cached.get("version") == ACTIVITY_VERSION and cached.get("remote") == updated and not (cached.get("provisional") and not freshness.recent(cached["activity"])):
            result[n] = cached["activity"]
        elif updated and (freshness.recent(p.get("createdAt")) or not freshness.recent(updated)):
            result[n] = freshness.timestamp(p["createdAt"] if freshness.recent(p.get("createdAt")) else updated)
            db.kv_set(key, {"version": ACTIVITY_VERSION, "remote": updated, "activity": result[n], "provisional": freshness.recent(p.get("createdAt"))})
        elif n not in missing:
            missing.append(n)
    projection = "createdAt updatedAt " + " ".join(_connection(name) for name in FIELDS)
    for start in range(0, len(missing), 4):
        batch = missing[start:start+4]
        prs = _read(repo, dict.fromkeys(batch, projection))
        for n in batch:
            p = prs[f"p{n}"]
            result[n] = _activity(repo, n, p) if p else 0
            db.kv_set(f"pr_activity:{repo}#{n}", {"version": ACTIVITY_VERSION, "remote": p and p["updatedAt"], "activity": result[n],
                                                    "provisional": freshness.recent(result[n])})
    for n in unavailable:
        db.kv_set(f"pr_activity:{repo}#{n}", {"version": ACTIVITY_VERSION, "remote": None, "activity": 1})
        result[n] = 1
    for n in result:
        key = f"pr_date_retry:{repo}#{n}"
        if db.kv_get(key):
            db.kv_set(key, 0)
    return result
