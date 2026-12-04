import { useEffect, useState } from "react";
import { t } from "../i18n";

type Rule = { id: number; text: string; trigger: string; status: string; source_item: number | null; revision: number };

export function WorkspaceRules() {
  const [rows, setRows] = useState<Rule[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<Rule | null>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  async function load() {
    setError("");
    try {
      const res = await fetch("/api/rules");
      if (!res.ok) throw Error(t("rules.loadError"));
      setRows((await res.json()).rules);
      setLoaded(true);
    } catch { setError(t("rules.loadError")); }
  }
  useEffect(() => { if (open) void load(); }, [open]);
  async function save(body: object, clear = false) {
    setBusy(true);
    setError("");
    try {
      const res = await fetch("/api/rules", { method: "POST", headers: { "Content-Type": "application/json", "X-AP-Console": "1" }, body: JSON.stringify(body) });
      const value = await res.json();
      if (!res.ok) throw Error(value.error || t("rules.saveError"));
      setRows(prev => [value, ...prev.filter(r => r.id !== value.id)]);
      if (clear) { setEditing(null); setText(""); }
    } catch (e) { setError(e instanceof Error ? e.message : t("rules.saveError")); }
    finally { setBusy(false); }
  }
  const button = "rounded-lg border border-line-strong px-3 py-1.5 text-[13px] hover:bg-hover disabled:opacity-50";
  return <section className="mt-5 rounded-xl border border-line-strong bg-panel">
    <h2><button type="button" aria-expanded={open} className="w-full px-4 py-3 text-left font-semibold" onClick={() => setOpen(!open)}>{t("rules.title")} <span aria-hidden="true" className="float-right text-fg-3">{open ? "−" : "+"}</span></button></h2>
    {open && <div className="space-y-3 border-t border-line-strong p-4">
      <form onSubmit={e => { e.preventDefault(); if (text.trim() && !busy) void save({ text, ...(editing && { id: editing.id, revision: editing.revision }) }, true); }}>
        <label className="block text-sm">{editing ? t("rules.edit") : t("rules.add")}
          <textarea value={text} maxLength={4000} disabled={busy} onChange={e => setText(e.target.value)} rows={3} placeholder={t("rules.hint")} className="mt-2 block w-full rounded-lg border border-line-strong bg-transparent p-3" />
        </label>
        <button className={button + " mt-2"} disabled={busy || !text.trim()}>{busy ? t("rules.saving") : t("rules.save")}</button>
        {editing && <button type="button" className={button} disabled={busy} onClick={() => { setEditing(null); setText(""); }}>{t("rules.cancel")}</button>}
      </form>
      {error && <div role="alert" className="text-sm">{error} <button type="button" className={button} onClick={load}>{t("rules.reload")}</button></div>}
      {loaded && (rows.length ? <input aria-label={t("rules.search")} placeholder={t("rules.search")} className="w-full rounded-lg border border-line-strong bg-transparent px-3 py-2 text-sm" value={query} onChange={e => setQuery(e.target.value)} /> : <p className="text-sm text-fg-2">{t("rules.empty")}</p>)}
      <ul>{rows.filter(r => (r.text + " " + r.trigger).toLowerCase().includes(query.toLowerCase())).map(r =>
        <li key={r.id} className="space-y-1 border-t border-line-strong py-3 text-sm">
          <p className="font-medium">{r.text}</p>
          {r.trigger && <p className="text-fg-2">{r.trigger}</p>}
          {r.source_item && <a className="underline" href={`#/t/${r.source_item}`}>{t("rules.case")} #{r.source_item}</a>}
          <div className="flex items-center gap-3 text-xs text-fg-2"><span>{r.status === "active" ? t("rules.active") : t("rules.paused")}</span>
            <button type="button" disabled={busy} className="underline" onClick={() => { setEditing(r); setText([r.trigger, r.text].filter(Boolean).join(" — ")); }}>{t("rules.edit")}</button>
            <button type="button" disabled={busy} className="underline" onClick={() => save({ id: r.id, revision: r.revision, enabled: r.status !== "active" })}>{r.status === "active" ? t("rules.pause") : t("rules.enable")}</button>
          </div>
        </li>)}</ul>
    </div>}
  </section>;
}
