export type DiffLine = { kind: "hunk" | "context" | "added" | "removed"; text: string };
export type SideRow = { kind: "hunk" | "context" | "change"; left: string | null; right: string | null };

/** A unified diff (as the backend stores it) into rows; the ---/+++ file headers are dropped. */
export function parseUnifiedDiff(diff: string): DiffLine[] {
  const rows: DiffLine[] = [];
  for (const line of diff.split("\n")) {
    if (line.startsWith("--- ") || line.startsWith("+++ ") || line === "") continue;
    if (line.startsWith("@@")) rows.push({ kind: "hunk", text: line });
    else if (line.startsWith("+")) rows.push({ kind: "added", text: line.slice(1) });
    else if (line.startsWith("-")) rows.push({ kind: "removed", text: line.slice(1) });
    else rows.push({ kind: "context", text: line.slice(1) });
  }
  return rows;
}

/** Side-by-side rows: a run of removed lines is paired, line by line, with the
 *  run of added lines right after it; the longer run's extra lines face a blank. */
export function sideBySide(lines: DiffLine[]): SideRow[] {
  const rows: SideRow[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.kind === "hunk" || line.kind === "context") {
      rows.push({ kind: line.kind, left: line.text, right: line.text });
      i += 1;
      continue;
    }
    const removed: string[] = [];
    const added: string[] = [];
    while (i < lines.length && lines[i].kind === "removed") removed.push(lines[i++].text);
    while (i < lines.length && lines[i].kind === "added") added.push(lines[i++].text);
    for (let k = 0; k < Math.max(removed.length, added.length); k++) {
      rows.push({ kind: "change", left: removed[k] ?? null, right: added[k] ?? null });
    }
  }
  return rows;
}
