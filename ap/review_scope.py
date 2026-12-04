"""Per-workspace author restrictions, applied to the current pull request description."""
import re
import unicodedata

from . import db, gh, site
from .core import CFG


def settings():
    rules = db.kv_get("review_author_body_keywords", CFG.get("review_author_body_keywords", {}))
    return {author.casefold(): word for author, word in (rules or {}).items() if word}


def change(author, keyword):
    if not isinstance(author, str) or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?", author):
        raise ValueError(site.t("Enter a GitHub username", "Ingresá un usuario de GitHub"))
    if not isinstance(keyword, str) or len(keyword) > 100:
        raise ValueError(site.t("Enter a keyword up to 100 characters", "Ingresá una palabra clave de hasta 100 caracteres"))
    with db.tx():
        rules = settings()
        login = author.casefold()
        if keyword.strip():
            rules[login] = keyword.strip()
        else:
            rules.pop(login, None)
        db.kv_set("review_author_body_keywords", rules)
    return rules


def _fold(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.casefold()) if not unicodedata.combining(c))


def allows(repo, number, pr=None, *, rules=None):
    if rules is None:
        rules = settings()
    if not rules:
        return True
    pr = pr or {}
    login = (pr.get("author") or {}).get("login")
    if not login or (login.casefold() in rules and "body" not in pr):
        pr = gh.pr_view(repo, number)
        login = (pr.get("author") or {}).get("login")
        if not login or (login.casefold() in rules and "body" not in pr):
            raise RuntimeError("GitHub review metadata is incomplete")
    word = rules.get(login.casefold())
    return not word or bool(re.search(r"(?<!\w)" + re.escape(_fold(word)) + r"(?!\w)", _fold(pr.get("body") or "")))


def keep(it, pr=None):
    if allows(it["repo"], it["pr"], pr):
        return True
    with db.tx():
        db.x("UPDATE artifacts SET outcome='superseded', outcome_at=strftime('%s','now') WHERE item_id=? AND kind='approval' "
             "AND outcome IS NULL AND json_extract(content,'$.kind')='github_review'", it["id"])
        db.update_item(it["id"], status="dropped", data={"outside_review_scope": True, "needs_you": False},
                       note=site.t("PR description outside this author's review scope", "La descripción del PR queda fuera del filtro de este autor"))
    return False
