import { memo, useId } from "react";

import { ProductionMachine } from "./station-production";
import { ServiceMachine } from "./station-service";
import type { WorkshopRole } from "./workshop-floor";

function Commander({ finish }: { finish: string }) {
  return (
    <g className="commander-machine">
      <path className="machine-plate" d="M53 95 69 83l15 3 3 17-16 8-18-5Zm141-1 16-11 15 3 3 17-16 8-18-5Z" />
      <path className="machine-structure" d="M69 93V42l17-18h110l17 18v51" strokeWidth="13" />
      <path className="machine-metal" d="M69 93V42l17-18h110l17 18v51" stroke={finish} strokeWidth="8" />
      <path className="machine-engraving" d="m77 41 13-13h102l13 13M75 87V47m132 0v40" />
      <path className="machine-structure" d="M72 44h138" strokeWidth="8" />
      <path className="machine-metal" d="M72 43h138" stroke={finish} strokeWidth="4" />
      <path className="machine-engraving" d="M89 39v5m24-5v5m27-5v5m28-5v5m23-5v5" />
      <path className="machine-plate" d="m91 95 17-13h65l19 13v10l-19 10h-65l-17-10Z" />
      <path className="machine-surface" d="m91 95 17-13h65l19 13-19 10h-65Z" />
      <ellipse className="commander-index-base" cx="142" cy="94" rx="26" ry="9" />
      <path className="machine-engraving" d="M101 94h13m54 0h14m-56-10 6 4m26-4-6 4" />
      <g className="machine-motion commander-index">
        <path className="commander-index-mark" d="m131 93 10-5 14 6-11 5Z" />
        <path className="machine-engraving" d="m135 94 7-3 6 3-6 3Z" />
      </g>
      <g className="machine-motion commander-head" data-motion-part="primary">
        <path className="commander-head-body" d="m118 46 10-8h26l10 8v13l-9 7h-27l-10-7Z" fill={finish} />
        <path className="machine-engraving" d="M123 48h36m-34 12h32" />
        <path className="commander-head-window" d="M128 50h26v8h-26Z" />
        <path className="machine-motion commander-head-light" d="M133 54h16" />
        <path className="machine-plate" d="M136 66h10v9l-5 4-5-4Z" />
      </g>
      <g className="commander-ports">
        <path d="M82 59v15m-2-11h4m-4 7h4m118-11v15m-2-11h4m-4 7h4" />
        <path className="machine-motion commander-route-light" d="M109 94h7m51 0h7" />
      </g>
    </g>
  );
}

export const StationMachine = memo(function StationMachine({ role }: { role: WorkshopRole }) {
  const id = useId();
  const gradientId = id + "-metal";
  const finish = "url(#" + gradientId + ")";
  const production = role === "document" || role === "catalog" || role === "change";

  return (
    <svg className="station-machine" viewBox="0 0 280 126" aria-hidden="true" focusable="false">
      <defs>
        <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
          <stop className="machine-highlight" offset="0" />
          <stop className="machine-midtone" offset=".45" />
          <stop className="machine-shade" offset="1" />
        </linearGradient>
      </defs>
      <ellipse className="machine-shadow" cx="143" cy="111" rx="117" ry="9" />
      <path className="machine-bench" d="m21 103 48-20h154l36 20v5l-41 12H61l-40-12Z" />
      <path className="machine-bench-top" d="m21 103 48-20h154l36 20-42 11H62Z" />
      <path className="machine-engraving" d="m38 103 36-15h142l26 15-25 7H64Z M26 108l37 10h152l40-10" />
      <path className="machine-engraving" d="M77 91 64 108m143-17 11 17m-124 1h84" />
      {role === "orchestrator" ? <Commander finish={finish} />
        : production ? <ProductionMachine role={role} finish={finish} />
          : <ServiceMachine role={role} finish={finish} />}
    </svg>
  );
});
