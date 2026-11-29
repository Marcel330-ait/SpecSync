import "./station-production.css";

type ProductionRole = "document" | "catalog" | "change";

function OpticalScanner({ finish }: { finish: string }) {
  return (
    <g className="production-machine production-scanner">
      <path className="machine-plate" d="M51 91h23l8 5-13 6H53l-9-4Zm151 0h23l8 5-13 6h-16l-9-4Z" />
      <path className="production-housing" d="M55 91V34l13-12h141l16 12v57h-14V43H69v48Z" fill={finish} />
      <path className="production-inset" d="M69 29h140l9 10H60Z" />
      <path className="production-etch" d="M80 34h119m-136 13v33m154-33v33" />
      <path className="machine-plate" d="m81 89 15-11h85l24 17-16 10H99Z" />
      <path className="production-stock" d="m89 89 14-10h71l21 15-14 8h-71Z" />
      <path className="production-etch" d="m110 85 42 0m-50 4h66m-62 5h70m-62 4h44" />
      <path className="production-inset" d="M61 48h5v13h-5Zm153 0h5v13h-5Z" />
      <g className="machine-motion production-scanner-head" data-motion-part="primary">
        <path className="production-beam production-live" d="M136 59h8l5 30h-18Z" />
        <path className="production-bolt" d="m124 37 7-5h18l7 5v14h-32Z" />
        <path className="production-housing" d="M118 46h44v8l-10 9h-24l-10-9Z" fill={finish} />
        <path className="production-inset" d="M131 52h18v5h-18Z" />
        <path className="production-signal production-live" d="M135 56h10v2h-10Z" />
        <path className="production-etch" d="M125 49h28" />
      </g>
      <circle className="production-bolt" cx="62" cy="85" r="2.4" />
      <circle className="production-bolt" cx="217" cy="85" r="2.4" />
    </g>
  );
}

function SortingCarousel({ finish }: { finish: string }) {
  return (
    <g className="production-machine production-sorter">
      <path className="machine-plate" d="m53 96 14-10h47l15 10v7l-16 6H68l-15-6Z" />
      <path className="machine-surface" d="m53 96 14-10h47l15 10-16 6H68Z" />
      <path className="production-housing" d="M76 90V54l7-9h15l7 9v36l-8 7H83Z" fill={finish} />
      <path className="production-inset" d="M82 59h16v8H82Z" />
      <path className="production-etch" d="M84 75h12m-12 5h12m-12 5h12" />
      <path className="production-housing" d="M149 95a47 13 0 0 1 94 0v5a47 13 0 0 1-94 0Z" fill={finish} />
      <ellipse className="machine-surface" cx="196" cy="95" rx="47" ry="13" />
      <ellipse className="production-inset" cx="196" cy="94" rx="12" ry="4" />
      <path className="production-etch" d="M158 96h24m28 0h23m-50 8 12-6m1-8 11-6" />
      <path className="machine-motion production-stock production-cargo-source" d="m160 93 10-7 13 3-10 7Zm0 0v5l13 3v-5m0 5 10-7v-5Z" />
      <path className="machine-motion production-stock production-live production-cargo-destination" d="m195 93 10-7 13 3-10 7Zm0 0v5l13 3v-5m0 5 10-7v-5Z" />
      <path className="production-stock" d="m219 97 9-5 9 2-8 5Zm0 0v4l10 2v-4m0 4 8-5v-4Z" />
      <g className="machine-motion arm-drive production-picker" data-motion-part="primary">
        <path className="machine-structure" d="M92 56 122 31h31l23 14" strokeWidth="15" />
        <path className="machine-metal" d="M92 56 122 31h31l23 14" stroke={finish} strokeWidth="11" />
        <path className="production-etch" d="m102 49 21-15h27l18 9" />
        <g className="machine-motion production-picker-tool">
          <path className="machine-structure" d="M153 38l23 8" strokeWidth="6" />
          <path className="machine-metal" d="M153 38l23 8" stroke={finish} strokeWidth="3" />
          <path className="production-housing" d="M165 41h22v17l-5 6h-12l-5-6Z" fill={finish} />
          <path className="production-inset" d="M170 49h12v5h-12Z" />
          <g className="machine-motion production-picker-clamp">
            <path className="production-etch production-claw" d="M170 62v9l4 3m8-12v9l-4 3" />
            <g className="machine-motion production-live production-pick-cargo">
              <path className="production-stock" d="m169 76 7-4 9 3-7 4Zm0 0v6l9 3v-6m0 6 7-4v-6" />
            </g>
          </g>
        </g>
        <circle className="machine-ring" cx="122" cy="31" r="6.4" fill={finish} />
        <circle className="production-bolt" cx="122" cy="31" r="2.4" />
        <circle className="machine-ring" cx="153" cy="31" r="5.6" fill={finish} />
        <circle className="production-bolt" cx="153" cy="31" r="2.1" />
      </g>
      <circle className="machine-ring" cx="92" cy="56" r="8" fill={finish} />
      <circle className="production-bolt" cx="92" cy="56" r="3" />
    </g>
  );
}

function ComparisonPress({ finish }: { finish: string }) {
  return (
    <g className="production-machine production-press">
      <path className="machine-plate" d="m70 94 23-15h94l25 15v9l-24 10H94l-24-10Z" />
      <path className="machine-surface" d="m70 94 23-15h94l25 15-24 10H94Z" />
      <path className="production-housing" d="M80 90V36l13-14 26-5h57l9 10v18h-34l-12-7h-24l-15 10v40l-10 6Z" fill={finish} />
      <path className="production-inset" d="M88 49h7v28h-7Zm63-28h25l5 7v8h-30Z" />
      <path className="production-etch" d="M101 27h28m-26 5h22m-34 22v18m60-29h24m-96 55h22m77 0h17" />
      <path className="production-stock" d="m110 93 14-12h25l9 7-13 10h-28Zm45 1 14-12h23l10 8-14 10h-26Z" />
      <path className="production-etch" d="m124 86 21 .7m-25 4 20 .4m24-.4 20 .6m-23 3 21 1" />
      <g className="machine-motion production-press-head" data-motion-part="primary">
        <path className="production-inset" d="M153 40h21v20h-21Z" />
        <path className="production-housing" d="M156 41h15v21h-15Z" fill={finish} />
        <path className="production-housing" d="M131 56h65v12l-9 7h-47l-9-7Z" fill={finish} />
        <path className="production-inset" d="M139 60h47v5h-47Z" />
        <path className="production-bolt" d="M140 73h13v6h-13Zm34 0h13v6h-13Z" />
        <path className="production-etch" d="M150 63h7m10 0h7" />
      </g>
      <path className="machine-plate" d="m199 71 11-5 14 6v19l-13 5-12-6Z" />
      <path className="production-display" d="m203 74 7-3 10 4v11l-8 4-9-4Z" />
      <path className="machine-motion production-live production-gauge" d="m206 82 2 1 2-4 2 5 4-1" />
    </g>
  );
}

export function ProductionMachine({ role, finish }: { role: ProductionRole; finish: string }) {
  if (role === "document") return <OpticalScanner finish={finish} />;
  if (role === "catalog") return <SortingCarousel finish={finish} />;
  return <ComparisonPress finish={finish} />;
}
