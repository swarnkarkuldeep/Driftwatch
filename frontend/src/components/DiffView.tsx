import { parseUnifiedDiff, sideBySide } from "../lib/diff";

/** Before and after, side by side, from the stored unified diff. Removed and
 *  added text carry a sign as well as a tint, so the change reads without colour. */
export function DiffView({ diff }: { diff: string }) {
  const rows = sideBySide(parseUnifiedDiff(diff));
  const cell = (text: string | null, side: "left" | "right", kind: string) => {
    const changed = kind === "change" && text !== null;
    const tint = changed ? (side === "left" ? "bg-new/10" : "bg-fixed/12") : "";
    const sign = changed ? (side === "left" ? "−" : "+") : "";
    return (
      <td className={`w-1/2 align-top px-3 py-1.5 ${tint} ${side === "left" ? "border-r border-line" : ""}`}>
        {kind === "hunk" ? null : (
          <span className="flex gap-2">
            <span className="w-3 shrink-0 select-none text-muted" aria-hidden="true">{sign}</span>
            <span className="whitespace-pre-wrap break-words">{text ?? ""}</span>
            {changed && <span className="sr-only">{side === "left" ? "(removed)" : "(added)"}</span>}
          </span>
        )}
      </td>
    );
  };
  return (
    <div className="overflow-x-auto rounded-xl border border-line">
      <table className="w-full min-w-[36rem] table-fixed border-collapse font-mono text-[13px] leading-relaxed">
        <thead>
          <tr className="bg-rail text-left font-sans text-xs text-muted">
            <th className="border-r border-line px-3 py-2 font-medium">Before</th>
            <th className="px-3 py-2 font-medium">After</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => row.kind === "hunk" && i > 0 ? (
            <tr key={i}><td colSpan={2} className="border-y border-line bg-rail px-3 py-1 font-sans text-xs text-muted">Further down the page</td></tr>
          ) : row.kind === "hunk" ? null : (
            <tr key={i} className="border-t border-line first:border-t-0">{cell(row.left, "left", row.kind)}{cell(row.right, "right", row.kind)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
