"""Bind outgoing inline review text to its candidates, source evidence and reviewed revision."""
import hashlib
import json
import base64
import re
from urllib.parse import quote as urlquote
from pathlib import PurePosixPath

from . import gh, site, skills
from .core import run


def stamp(repo, pr, head, body, comments):
    rules = skills.pack("review") if site.feature("personal_skills") else ""
    data = ["review-evidence-v1", rules, repo, pr, head, body, comments]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


_PIN = re.compile(r"\b[0-9a-f]{7,40}\b", re.I)
_EXTERNAL = re.compile(r"\b(?:pin(?:s|ned|ada|ado)?|action|sdk|upstream|dependenc\w*|librer[ií]a|library)\b", re.I)


def external_proof(ref):
    """Read one public source excerpt through the same read-only GitHub integration."""
    repo, sha = ref.get("repo", ""), ref.get("sha", "")
    path, line, quote = ref.get("path", ""), ref.get("line"), ref.get("quote", "").strip()
    if not (re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and re.fullmatch(r"[a-f0-9]{40}", sha) and
            path and not PurePosixPath(path).is_absolute() and ".." not in PurePosixPath(path).parts and
            isinstance(line, int) and line >= 1 and quote):
        raise ValueError("dependency evidence requires an immutable GitHub file, line and quotation")
    if repo not in {site.slug(key) for key in site.CFG["repos"]}:
        if gh.api(f"repos/{repo}").get("visibility") != "public":
            raise ValueError("dependency source is outside the configured repositories")
    data = gh.api(f"repos/{repo}/contents/{urlquote(path)}?ref={sha}")
    if data.get("encoding") != "base64" or data.get("size", 0) > 1024 * 1024:
        raise ValueError("dependency source unavailable")
    lines = base64.b64decode(data["content"]).decode().splitlines()
    cited = quote.splitlines()
    if [s.strip() for s in lines[line-1:line-1+len(cited)]] != [s.strip() for s in cited]:
        raise ValueError("dependency quotation differs at the pinned commit")


def validate(out, candidates, anchors, wt, head):
    candidate_ids = {c["id"] for c in candidates}
    accounted = {d.get("id") for d in out["dropped"] if str(d.get("reason") or "").strip()}
    accepted = set()
    files = {}
    for comment in out["comments"]:
        ids = set(comment.get("candidate_ids") or [])
        if not ids or not ids <= candidate_ids or ids & (accepted | accounted):
            raise ValueError("unknown, missing or duplicate candidate attribution")
        accepted.update(ids)
        if comment["line"] not in anchors.get(comment["path"], ()):
            raise ValueError("comment has no line in the reviewed diff")
        proof = comment.get("proof") or {}
        if not all(str(proof.get(k) or "").strip() for k in ("impact", "countercheck", "path", "quote")):
            raise ValueError("missing concrete impact, countercheck or source quotation")
        wording = " ".join([comment["body"], proof["impact"], proof["countercheck"]])
        references = proof.get("dependencies") or []
        if _EXTERNAL.search(wording) and _PIN.search(wording) and not references:
            raise ValueError("claim about a pinned dependency lacks evidence from its implementation")
        for ref in references:
            external_proof(ref)
        path = PurePosixPath(proof["path"])
        if path.is_absolute() or ".." in path.parts or not isinstance(proof.get("line"), int) or proof["line"] < 1:
            raise ValueError("invalid source location")
        if path not in files:
            blob = run(["git", "-C", str(wt), "show", f"{head}:{path}"], timeout=15)
            if blob.returncode:
                raise ValueError("evidence file unavailable at the reviewed commit")
            files[path] = blob.stdout.splitlines()
        lines, start, quote = files[path], proof["line"] - 1, proof["quote"].strip().splitlines()
        if start < 0 or not quote or [s.strip() for s in lines[start:start+len(quote)]] != [s.strip() for s in quote]:
            raise ValueError("source quotation differs at the reviewed commit")
    if candidate_ids - (accepted | accounted):
        raise ValueError("verifier omitted candidates")
