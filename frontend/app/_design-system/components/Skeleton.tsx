import type { CSSProperties } from "react";

/** One decorative placeholder block. Wrap blocks in SkeletonGroup so loading is announced once. */
export function Skeleton({ width = "100%", height = 14, circle }: { width?: CSSProperties["inlineSize"]; height?: CSSProperties["blockSize"]; circle?: boolean }) {
  return <span aria-hidden="true" className={`au-skeleton au-skeleton--block${circle ? " au-skeleton--circle" : ""}`} style={{ inlineSize: circle ? height : width, blockSize: height }} />;
}

export function SkeletonGroup({ label, lines = 3 }: { label: string; lines?: number }) {
  return (
    <div className="au-skeleton-group" role="status" aria-busy="true">
      <span className="au-sr-only">{label}</span>
      {Array.from({ length: lines }, (_, i) => <Skeleton key={i} width={i === lines - 1 && lines > 1 ? "60%" : "100%"} />)}
    </div>
  );
}
