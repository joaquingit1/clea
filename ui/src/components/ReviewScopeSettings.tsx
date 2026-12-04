import { useEffect, useState } from "react";
import { t } from "../i18n";

export function ReviewScopeSettings() {
  const [rules, setRules] = useState<Record<string, string> | null>(null);
  const [author, setAuthor] = useState("");
  const [keyword, setKeyword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  async function sync(change?: { author: string; keyword: string }) {
    setBusy(true);
    setError(false);
    try {
      const response = await fetch("/api/review-scope", change && {
        method: "POST", headers: { "Content-Type": "application/json", "X-AP-Console": "1" }, body: JSON.stringify(change),
      });
      if (!response.ok) throw Error();
      const saved = await response.json();
      setRules(saved);
      if (change && (change.keyword || change.author === author)) { setAuthor(""); setKeyword(""); }
    } catch { setError(true); }
    finally { setBusy(false); }
  }
  useEffect(() => { void sync(); }, []);
  return <section className="mt-4 rounded-xl border border-line-strong px-4 py-3">
    <h2 className="text-sm font-semibold">{t("scope.title")}</h2>
    <p className="mt-1 text-[13px] text-fg-2">{t("scope.hint")}</p>
    {rules && <ul className="my-2">{Object.entries(rules).map(([login, word]) => <li key={login} className="flex flex-wrap items-center gap-3 py-1 text-sm">
      <strong>{login}</strong><span>{word}</span>
      <button disabled={busy} className="underline" onClick={() => { setAuthor(login); setKeyword(word); }}>{t("scope.edit")}</button>
      <button disabled={busy} className="underline" onClick={() => sync({ author: login, keyword: "" })}>{t("scope.remove")}</button>
    </li>)}</ul>}
    <form className="mt-3 flex flex-wrap items-end gap-2" onSubmit={e => { e.preventDefault(); void sync({ author: author.trim(), keyword: keyword.trim() }); }}>
      <label className="grid gap-1 text-xs">{t("scope.author")}<input className="rounded border px-2 py-1 text-sm" required maxLength={39}
        pattern="[a-zA-Z0-9][a-zA-Z0-9\-]*" value={author} onChange={e => setAuthor(e.target.value)} /></label>
      <label className="grid gap-1 text-xs">{t("scope.keyword")}<input className="rounded border px-2 py-1 text-sm" required maxLength={100}
        value={keyword} onChange={e => setKeyword(e.target.value)} /></label>
      <button className="rounded border px-3 py-1 text-sm" disabled={busy || rules === null || !keyword.trim() || !author.trim()}>{t("scope.save")}</button>
    </form>
    {error && <p role="alert" className="mt-1 text-sm">{t("scope.error")} <button className="underline" onClick={() => sync()}>{t("scope.reload")}</button></p>}
  </section>;
}
