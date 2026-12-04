"""Authored PR context from the same GitHub snapshot the worker already reads."""
import json
import re

from . import db, prbody, site

_SLACK = re.compile(r"https://[\w-]+\.slack\.com/archives/[A-Z0-9]+/p\d+", re.I)
_TICKET = re.compile(r"\b[A-Z][A-Z0-9_]{1,15}-[1-9]\d*\b")
_ISSUE = re.compile(r"\b(?:closes?|fix(?:es|ed)?|resolves?)\s+#(\d+)\b", re.I)


def describe(repo, pr):
    body = re.sub(r"<!--.*?-->", "", pr.get("body") or "", flags=re.S)
    intro, sections = prbody.parse(body)
    context = []
    if text := "\n".join(intro).strip():
        context.append({"title": "", "text": text[:1100]})
    tickets = list(_TICKET.findall(pr.get("title") or ""))
    for section in sections:
        text = "\n".join(section["lines"]).strip()
        if re.search(r"ticket|jira|source|origen|issue|original report", section["title"], re.I):
            tickets.extend(_TICKET.findall(text))
        if text and not re.search(r"coderabbit|checklist", section["title"], re.I):
            context.append({"title": section["title"], "text": text[:1100]})
    links = list(dict.fromkeys(_SLACK.findall(body)))
    links.extend(f"https://github.com/{site.slug(repo)}/issues/{n}" for n in dict.fromkeys(_ISSUE.findall(body)))
    return {"sections": context[:6], "links": links, "tickets": list(dict.fromkeys(tickets))}


def remember(repo, n, pr):
    if "body" in pr and pr.get("headRefOid"):
        key = f"pr_description:{repo}#{n}"
        value = {"head": pr["headRefOid"], "updated": pr.get("updatedAt"), **describe(repo, pr)}
        if db.kv_get(key) != value:
            db.kv_set(key, value)


def read(repo, n):
    row = db.q1("SELECT data FROM prs WHERE repo=? AND number=? AND own=1", repo, n)
    if row:
        pr = json.loads(row["data"])
        data = db.kv_get(f"pr_description:{repo}#{n}") or {}
        if data.get("head") == pr.get("headRefOid") and data.get("updated") == pr.get("updatedAt") and data:
            return data
        return describe(repo, pr)
    return None
