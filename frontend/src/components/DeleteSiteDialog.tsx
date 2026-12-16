import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { Site } from "../api/types";
import { Button } from "./ui";

/** Confirm, then delete a site and everything it owns (DELETE /api/sites/{id}, D29). */
export function DeleteSiteDialog({ site, open, crawling = false, onClose, onDeleted }: {
  site: Site; open: boolean; crawling?: boolean; onClose: () => void; onDeleted: (id: number) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) { setError(null); dialog.showModal?.(); }
    else if (!open && dialog.open) dialog.close();
  }, [open]);

  async function confirm() {
    setDeleting(true); setError(null);
    try {
      await api.deleteSite(site.id);
      onDeleted(site.id);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setDeleting(false);
    }
  }

  return (
    <dialog ref={ref} onClose={onClose} aria-labelledby="delete-site-title"
      className="m-auto w-[min(28rem,calc(100vw-2rem))] rounded-2xl border border-line bg-paper p-0 text-text backdrop:bg-black/40">
      <div className="p-6">
        <h2 id="delete-site-title" className="m-0 text-lg font-semibold">Delete {site.name}?</h2>
        <p className="mt-1 break-all font-mono text-sm text-muted">{site.url}</p>
        <p className="mt-4 text-sm">
          This also deletes all of its crawl history and findings. It can't be undone.
          {crawling && " The crawl that is running now is stopped."}
        </p>
        {error && <p role="alert" className="mt-4 rounded-lg border border-line px-3 py-2 text-sm text-new">{error}</p>}
        <div className="mt-6 flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button type="button" onClick={confirm} disabled={deleting}
            className="!border-new !bg-new !text-white hover:opacity-90">Delete site</Button>
        </div>
      </div>
    </dialog>
  );
}
