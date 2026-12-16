import { useId } from "react";

/** Health as a water level: the filled area's top edge is the score, crawl by
 *  crawl, so the latest score sits on the waterline it came from. */
export function Waterline({ scores, height = 64, className = "" }: { scores: (number | null)[]; height?: number; className?: string }) {
  const id = useId();
  const points = scores.filter((s): s is number => s !== null);
  if (points.length === 0) return null;
  const series = points.length === 1 ? [points[0], points[0]] : points;
  const width = 100;
  const x = (i: number) => (i / (series.length - 1)) * width;
  const y = (s: number) => height - (s / 100) * (height - 4) - 2;
  const top = series.map((s, i) => `${i === 0 ? "M" : "L"}${x(i).toFixed(2)},${y(s).toFixed(2)}`).join(" ");
  return (
    <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" className={className} aria-hidden="true">
      <defs>
        <clipPath id={id}><rect width={width} height={height} /></clipPath>
      </defs>
      <g clipPath={`url(#${id})`}>
        <path d={`${top} L${width},${height} L0,${height} Z`} fill="currentColor" opacity={points.length === 1 ? 0.06 : 0.1} />
        <path d={top} fill="none" stroke="currentColor" strokeWidth={2} opacity={0.45} vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
      </g>
    </svg>
  );
}
