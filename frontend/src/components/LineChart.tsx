import { useState } from "react";

export type Point = { label: string; value: number | null };

/** One series over crawls: a 2px line, recessive grid, a crosshair and
 *  tooltip on hover or keyboard focus, and a table view of the same numbers. */
export function LineChart({ title, points, unit = "", max }: { title: string; points: Point[]; unit?: string; max?: number }) {
  const [active, setActive] = useState<number | null>(null);
  const [table, setTable] = useState(false);
  const values = points.map((p) => p.value).filter((v): v is number => v !== null);
  const top = max ?? niceCeil(Math.max(1, ...values));
  const W = 560, H = 160, padL = 36, padB = 22, padT = 8;
  const x = (i: number) => padL + (points.length === 1 ? (W - padL) / 2 : (i / (points.length - 1)) * (W - padL - 8));
  const y = (v: number) => padT + (1 - v / top) * (H - padT - padB);
  const d = points.map((p, i) => (p.value === null ? "" : `${i === 0 || points[i - 1].value === null ? "M" : "L"}${x(i)},${y(p.value)}`)).join(" ");
  const fmt = (v: number | null) => (v === null ? "no data" : `${Math.round(v * 10) / 10}${unit}`);

  return (
    <figure className="m-0">
      <figcaption className="mb-3 flex items-baseline justify-between gap-4">
        <span className="text-sm font-medium">{title}</span>
        <button type="button" onClick={() => setTable(!table)} className="text-xs text-muted underline-offset-2 hover:underline">
          {table ? "Show chart" : "Show table"}
        </button>
      </figcaption>
      {table ? (
        <table className="w-full text-sm">
          <thead><tr className="text-left text-muted"><th className="py-1 font-normal">Crawl</th><th className="py-1 font-normal text-right">{title}</th></tr></thead>
          <tbody>{points.map((p) => <tr key={p.label} className="border-t border-line"><td className="py-1.5">{p.label}</td><td className="py-1.5 text-right">{fmt(p.value)}</td></tr>)}</tbody>
        </table>
      ) : values.length === 0 ? (
        <p className="py-10 text-center text-sm text-muted">No finished crawls yet.</p>
      ) : (
        <div className="relative">
          <svg viewBox={`0 0 ${W} ${H}`} className="w-full overflow-visible" role="img"
            aria-label={`${title}: ${points.map((p) => `${p.label} ${fmt(p.value)}`).join(", ")}`}>
            {[0, 0.5, 1].map((t) => (
              <g key={t}>
                <line x1={padL} x2={W} y1={y(top * t)} y2={y(top * t)} stroke="var(--line)" strokeWidth={1} />
                <text x={padL - 8} y={y(top * t) + 4} textAnchor="end" fontSize={11} fill="var(--muted)">{Math.round(top * t)}</text>
              </g>
            ))}
            <path d={d} fill="none" stroke="var(--text)" strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
            {points.map((p, i) => p.value !== null && (
              <circle key={i} cx={x(i)} cy={y(p.value)} r={active === i ? 5 : points.length > 24 ? 0 : 3}
                fill="var(--paper)" stroke="var(--text)" strokeWidth={2} />
            ))}
            {active !== null && <line x1={x(active)} x2={x(active)} y1={padT} y2={H - padB} stroke="var(--muted)" strokeDasharray="3 3" />}
            {/* Hit targets: one full-height column per crawl, wider than the mark. */}
            {points.map((p, i) => {
              const half = (W - padL) / Math.max(points.length - 1, 1) / 2;
              return (
                <rect key={`hit-${i}`} x={x(i) - half} y={0} width={half * 2} height={H} fill="transparent" tabIndex={0}
                  aria-label={`${p.label}: ${fmt(p.value)}`} onMouseEnter={() => setActive(i)} onFocus={() => setActive(i)}
                  onMouseLeave={() => setActive(null)} onBlur={() => setActive(null)} />
              );
            })}
            <text x={padL} y={H - 4} fontSize={11} fill="var(--muted)">{points[0]?.label}</text>
            <text x={W} y={H - 4} fontSize={11} fill="var(--muted)" textAnchor="end">{points[points.length - 1]?.label}</text>
          </svg>
          {active !== null && (
            <div className="pointer-events-none absolute -top-2 rounded-lg border border-line bg-paper px-2.5 py-1.5 text-xs shadow-sm"
              style={{ left: `${(x(active) / W) * 100}%`, transform: "translate(-50%, -100%)" }}>
              <div className="text-muted">{points[active].label}</div>
              <div className="font-medium">{fmt(points[active].value)}</div>
            </div>
          )}
        </div>
      )}
    </figure>
  );
}

function niceCeil(v: number): number {
  const step = 10 ** Math.floor(Math.log10(v));
  return Math.ceil(v / step) * step;
}
