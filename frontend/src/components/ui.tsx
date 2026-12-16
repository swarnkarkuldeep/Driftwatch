import type { ButtonHTMLAttributes, ReactNode } from "react";
import type { FindingStatus } from "../api/types";
import { STATUS_LABELS } from "../lib/findings";
import { Icon } from "./Icon";

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "primary" | "quiet"; icon?: Parameters<typeof Icon>[0]["name"] };

export function Button({ variant = "quiet", icon, children, className = "", ...rest }: ButtonProps) {
  const look = variant === "primary"
    ? "bg-harbour text-on-harbour hover:opacity-90 dark:bg-on-harbour dark:text-harbour"
    : "border border-line bg-paper text-text hover:bg-rail";
  return (
    <button {...rest} className={`inline-flex items-center justify-center gap-2 rounded-lg px-3.5 h-9 text-sm font-medium
      transition-opacity disabled:opacity-50 disabled:cursor-not-allowed ${look} ${className}`}>
      {icon && <Icon name={icon} className="size-4" />}
      {children}
    </button>
  );
}

/** A status always carries its word; the colour (and the dashed ring for
 *  "not rechecked") repeats it, so it never relies on colour alone. */
export function StatusBadge({ status, count }: { status: FindingStatus; count?: number }) {
  const ring = status === "unverified" ? "border-dashed" : "border-solid";
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-full border ${ring} border-line px-2 py-0.5 text-xs text-text whitespace-nowrap`}>
      <span className="size-2 rounded-full" style={{ background: `var(--${status})` }} aria-hidden="true" />
      {STATUS_LABELS[status]}
      {count !== undefined && <span className="font-medium">{count}</span>}
    </span>
  );
}

export function Panel({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <section className={`rounded-2xl border border-line bg-paper ${className}`}>{children}</section>;
}

export function HarbourPanel({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <section className={`rounded-2xl bg-harbour text-on-harbour ${className}`}>{children}</section>;
}

export function Notice({ children }: { children: ReactNode }) {
  return <p className="rounded-xl border border-line bg-rail px-4 py-3 text-sm text-muted">{children}</p>;
}

export function healthWord(score: number | null): string {
  if (score === null) return "Not crawled yet";
  if (score >= 90) return "Healthy";
  if (score >= 70) return "Needs attention";
  return "Unhealthy";
}
