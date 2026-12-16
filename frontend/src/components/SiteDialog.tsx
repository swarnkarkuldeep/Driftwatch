import { useEffect, useRef, useState, type FormEvent } from "react";
import { api } from "../api/client";
import type { Site } from "../api/types";
import { Button } from "./ui";

const SCHEDULES: [number, string][] = [[1, "Every hour"], [6, "Every 6 hours"], [12, "Every 12 hours"], [24, "Every day"], [168, "Every week"]];

/** Add a site (no `site`) or edit one. Uses the native <dialog>: focus trap, Esc and backdrop for free. */
export function SiteDialog({ site, open, onClose, onSaved }: {
  site?: Site; open: boolean; onClose: () => void; onSaved: (site: Site) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [url, setUrl] = useState("");
  const [name, setName] = useState("");
  const [hours, setHours] = useState(24);
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      setUrl(site?.url ?? ""); setName(site?.name ?? ""); setHours(site?.interval_hours ?? 24);
      setEnabled(site?.enabled ?? true); setError(null);
      dialog.showModal();
    } else if (!open && dialog.open) dialog.close();
  }, [open, site]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setSaving(true); setError(null);
    try {
      const saved = site
        ? await api.updateSite(site.id, { name: name || undefined, interval_hours: hours, enabled })
        : await api.createSite({ url, name: name || undefined, interval_hours: hours, enabled });
      onSaved(saved);
      onClose();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  const schedules = SCHEDULES.some(([h]) => h === hours) ? SCHEDULES : [...SCHEDULES, [hours, `Every ${hours} hours`] as [number, string]];
  const field = "mt-1.5 block w-full rounded-lg border border-line bg-paper px-3 h-10 text-sm text-text";
  return (
    <dialog ref={ref} onClose={onClose} className="m-auto w-[min(28rem,calc(100vw-2rem))] rounded-2xl border border-line bg-paper p-0 text-text backdrop:bg-black/40">
      <form onSubmit={submit} className="p-6">
        <h2 className="m-0 text-lg font-semibold">{site ? `Edit ${site.name}` : "Add a site"}</h2>
        <p className="mt-1 mb-5 text-sm text-muted">{site ? site.url : "Driftwatch crawls it on this schedule and tracks what changes."}</p>
        {!site && (
          <label className="mb-4 block text-sm font-medium">Address
            <input required autoFocus type="text" inputMode="url" placeholder="https://example.com" value={url}
              onChange={(e) => setUrl(e.target.value)} className={`${field} font-mono`} />
          </label>
        )}
        <label className="mb-4 block text-sm font-medium">Name <span className="font-normal text-muted">(optional)</span>
          <input type="text" value={name} maxLength={200} onChange={(e) => setName(e.target.value)} className={field} />
        </label>
        <label className="mb-4 block text-sm font-medium">Schedule
          <select value={hours} onChange={(e) => setHours(Number(e.target.value))} className={field}>
            {schedules.map(([h, label]) => <option key={h} value={h}>{label}</option>)}
          </select>
        </label>
        <label className="mb-5 flex items-center gap-2.5 text-sm">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} className="size-4 accent-[var(--text)]" />
          Crawl on this schedule
        </label>
        {error && <p role="alert" className="mb-4 rounded-lg border border-line px-3 py-2 text-sm text-new">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" disabled={saving}>{site ? "Save changes" : "Add site"}</Button>
        </div>
      </form>
    </dialog>
  );
}
