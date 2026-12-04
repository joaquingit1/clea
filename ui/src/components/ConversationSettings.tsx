import { useEffect, useState } from "react";
import { t } from "../i18n";

export function ConversationSettings() {
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  async function sync(next?: boolean) {
    setBusy(true);
    setFailed(false);
    try {
      const res = await fetch("/api/social-replies", next === undefined ? {} : {
        method: "POST", headers: { "Content-Type": "application/json", "X-AP-Console": "1" }, body: JSON.stringify({ enabled: next }),
      });
      if (!res.ok) throw Error();
      const value = await res.json();
      if (typeof value.enabled !== "boolean") throw Error();
      setEnabled(value.enabled);
    } catch { setFailed(true); }
    finally { setBusy(false); }
  }
  useEffect(() => { void sync(); }, []);
  return <section className="mt-4 rounded-xl border border-line-strong px-4 py-3">
    <label className="flex cursor-pointer items-center justify-between gap-4 text-sm font-semibold">
      {t("social.title")}
      <input type="checkbox" role="switch" checked={enabled === true} disabled={busy || enabled === null} onChange={e => sync(e.target.checked)} />
    </label>
    <p className="mt-1 text-[13px] text-fg-2">{t("social.hint")}</p>
    {failed && <p role="alert" className="mt-1 text-sm">{t("social.error")} <button className="underline" onClick={() => sync()}>{t("rules.reload")}</button></p>}
  </section>;
}
