import "./station-service.css";

type ServiceRole = "sourcing" | "communication" | "doctor";

function SourcingIndexer({ finish }: { finish: string }) {
  return (
    <>
      <path className="machine-plate" d="m60 100 14-10 41 1 16 8v6l-15 5-42-2-14-4Z" />
      <path className="machine-surface" d="m60 100 14-10 41 1 16 8-15 6-42-2Z" />
      <path className="machine-structure" d="m92 94 3-32 26-7" strokeWidth="18" />
      <path className="machine-metal" d="m92 94 3-32 26-7" stroke={finish} strokeWidth="12" />
      <path className="machine-arm-center" d="m92 94 3-32 26-7" />
      <circle className="machine-ring" cx="94" cy="63" r="7" fill={finish} />
      <circle className="machine-bolt" cx="94" cy="63" r="2.9" />
      <path className="service-cover" d="m137 91 20-12 50 2 23 13-20 11-51-3Z" fill={finish} />
      <path className="machine-engraving" d="m145 91 16-8 43 2 17 9-14 8-45-2Z" />
      <g className="machine-motion sourcing-samples">
        <path className="service-cover" d="m157 89 11-6 19 1-10 6Zm20 2 10-6 19 1-9 6Zm20 3 9-6 12 5-9 5Z" fill="var(--equipment-pale)" />
        <path className="machine-engraving" d="m162 87 13 1m9 1 12 1m7 2 9 1" />
        <path className="service-mark" d="m158 95 16 1m9 1 13 1m5 1 8 1" />
      </g>
      <g className="machine-motion sourcing-head" data-motion-part="primary">
        <path className="service-cover" d="m111 52 15-23 21-7 16 11-7 17-27 17-12-5Z" fill={finish} />
        <path className="machine-surface" d="m126 29 21-7 16 11-7 10-20 5-16-8Z" />
        <path className="machine-engraving" d="m129 31 18-5 11 8-6 6-16 4-11-5Z" />
        <path className="service-cover" d="m132 52 13-5 9 5-3 9-14 6-9-6Z" fill="var(--equipment-dark)" />
        <path className="service-mark" d="m137 57 11-5m-10 8 10-5" />
        <circle className="machine-ring" cx="121" cy="55" r="8" fill={finish} />
        <circle className="machine-bolt" cx="121" cy="55" r="3" />
      </g>
    </>
  );
}

function CommunicationRelay({ finish }: { finish: string }) {
  return (
    <>
      <path className="machine-plate" d="m98 101 19-11h40l24 10v6l-24 5h-38l-21-5Z" />
      <path className="machine-surface" d="m98 101 19-11h40l24 10-24 6h-38Z" />
      <path className="machine-structure" d="M113 96l22-62 22 62m-34-24 24 1m-20-19h13m-24 39 32-20m-23 0 27 20" strokeWidth="5.8" />
      <path className="machine-metal" d="M113 96l22-62 22 62m-34-24 24 1m-20-19h13m-24 39 32-20m-23 0 27 20" stroke={finish} strokeWidth="3" />
      <path className="service-cover" d="m79 88 12-5 18 4v12l-13 6-17-5Z" fill={finish} />
      <path className="machine-engraving" d="m79 88 17 5 13-6m-13 6v11m-13-9 8 2m-8 1 8 2" />
      <path className="service-mark" d="m99 98 6-3" />
      <circle className="machine-ring" cx="135" cy="34" r="9" fill={finish} />
      <g className="machine-motion communication-dish" data-motion-part="primary">
        <path className="machine-structure" d="m135 34 19 12 14-7" strokeWidth="9" />
        <path className="machine-metal" d="m135 34 19 12 14-7" stroke={finish} strokeWidth="5" />
        <path className="service-cover" d="M159 20c8 19 35 31 58 29-17 17-43 18-56 4-13-13-12-23-2-33Z" fill={finish} />
        <path className="service-cover" d="M159 20c8 19 35 31 58 29-18 6-44-4-58-29Z" fill="var(--equipment-pale)" />
        <path className="machine-engraving" d="M158 29c12 20 33 30 50 26m-48-19c10 17 27 23 39 22m-34-14c7 11 16 15 24 16" />
        <path className="machine-structure" d="m184 45 13-16" strokeWidth="4" />
        <path className="machine-metal" d="m184 45 13-16" stroke={finish} strokeWidth="2" />
        <path className="service-cover" d="m194 29 5-7 7 4-4 6Z" fill="var(--equipment-dark)" />
      </g>
      <circle className="machine-bolt" cx="135" cy="34" r="3" />
    </>
  );
}

function DoctorInstrument({ finish }: { finish: string }) {
  return (
    <>
      <path className="machine-plate" d="m67 101 20-11h41l27 10v6l-23 7H87l-20-7Z" />
      <path className="machine-surface" d="m67 101 20-11h41l27 10-23 7H87Z" />
      <path className="machine-structure" d="M113 93C75 88 61 65 77 44c14-21 45-31 82-26 22 2 34 9 45 19" strokeWidth="17" />
      <path className="machine-metal" d="M113 93C75 88 61 65 77 44c14-21 45-31 82-26 22 2 34 9 45 19" stroke={finish} strokeWidth="12" />
      <path className="machine-arm-center" d="M113 93C75 88 61 65 77 44c14-21 45-31 82-26 22 2 34 9 45 19" />
      <path className="machine-engraving" d="m83 44-10-7m20-3-7-9m22 2-4-10m21 7-1-10m18 11 1-10m17 12 3-10m15 14 4-9" />
      <circle className="machine-ring" cx="112" cy="93" r="8" fill={finish} />
      <circle className="machine-bolt" cx="112" cy="93" r="3" />
      <path className="service-cover" d="m138 96 24-13h49l22 12-23 12h-51Z" fill={finish} />
      <path className="machine-engraving" d="m151 95 15-9h43l15 9-16 8h-46Zm13-1h48m-30-7v15m16-15v15" />
      <path className="machine-surface" d="m172 96 16-8 17 4v6l-15 5-18-4Z" />
      <path className="service-cover" d="m187 31 14-4 12 9v13l-10 7-15-7Z" fill={finish} />
      <path className="machine-engraving" d="m190 35 11-3 9 5m-9 4 9-4m-9 4v10" />
      <g className="machine-motion doctor-probe" data-motion-part="primary">
        <path className="service-cover" d="m193 48 12-2 4 4-2 11-6 3-7-4Z" fill="var(--equipment-dark)" />
        <path className="service-cover" d="m197 60 9-2 1 4-3 9-4 2-4-3Z" fill={finish} />
        <ellipse className="service-cover" cx="201" cy="72" rx="5.5" ry="2.5" fill="var(--equipment-pale)" />
        <path className="service-mark" d="m199 65 5-1" />
      </g>
    </>
  );
}

export function ServiceMachine({ role, finish }: { role: ServiceRole; finish: string }) {
  switch (role) {
    case "sourcing": return <SourcingIndexer finish={finish} />;
    case "communication": return <CommunicationRelay finish={finish} />;
    case "doctor": return <DoctorInstrument finish={finish} />;
  }
}
