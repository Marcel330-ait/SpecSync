import { ArrowRight, ArrowUpRight } from "lucide-react";
import { useLayoutEffect, useRef, useState, useSyncExternalStore, type RefObject } from "react";

import { agentRoles } from "../workflow/agent-types";
import { StationMachine } from "./station-machine";
import "./workshop-floor.css";

export type WorkshopRole = keyof typeof agentRoles;

export const stationStatuses = {
  idle: "Idle",
  assigned: "Assigned",
  working: "Working",
  waiting_human: "Waiting for review",
  waiting_supplier: "Waiting for supplier",
  waiting_model: "Waiting for model",
  waiting_external: "Waiting for external event",
  paused: "Paused",
  retrying: "Retrying",
  failed: "Failed",
  completed: "Completed",
  cancelled: "Cancelled",
} as const;

export type StationStatus = keyof typeof stationStatuses;
export type WorkshopStation = { status: StationStatus; detail?: string | null };
export type WorkshopHandoff = { id: string; from: WorkshopRole; to: WorkshopRole };

const idleStation: WorkshopStation = { status: "idle" };
const roleOrder = Object.keys(agentRoles) as WorkshopRole[];

function observePageVisibility(listener: () => void) {
  document.addEventListener("visibilitychange", listener);
  return () => document.removeEventListener("visibilitychange", listener);
}

function pageVisible() {
  return !document.hidden;
}

function Station({
  role, station, selected, handoff, onSelectRole,
}: {
  role: WorkshopRole;
  station: WorkshopStation;
  selected: boolean;
  handoff?: "source" | "destination";
  onSelectRole: (role: WorkshopRole) => void;
}) {
  const name = agentRoles[role].title;
  const status = stationStatuses[station.status];
  return (
    <li className="workshop-station-cell" data-role={role}>
      <button type="button" className="workshop-station" data-state={station.status} data-handoff={handoff}
        aria-pressed={selected} onClick={() => onSelectRole(role)}>
        <span className="workshop-station-top">
          <span className="workshop-station-name">{name}</span>
          <ArrowUpRight size={16} strokeWidth={1.6} aria-hidden="true" />
        </span>
        <span className="workshop-station-art"><StationMachine role={role} /></span>
        <span className="workshop-station-status">
          <span className="workshop-state-lamp" aria-hidden="true" />{status}
        </span>
        {station.detail ? <span className="workshop-station-detail" title={station.detail}>{station.detail}</span> : null}
      </button>
    </li>
  );
}

function HandoffTrack({
  stage, handoff,
}: {
  stage: RefObject<HTMLDivElement | null>;
  handoff: WorkshopHandoff;
}) {
  const { from, to } = handoff;
  const [path, setPath] = useState("");

  useLayoutEffect(() => {
    const element = stage.current;
    const source = element?.querySelector(`[data-role="${from}"]`);
    const destination = element?.querySelector(`[data-role="${to}"]`);
    if (!element || !source || !destination) return;

    function measure() {
      if (!element || !source || !destination) return;
      const container = element.getBoundingClientRect();
      const first = source.getBoundingClientRect();
      const second = destination.getBoundingClientRect();
      const x1 = Math.round(first.x + first.width / 2 - container.x);
      const x2 = Math.round(second.x + second.width / 2 - container.x);
      const sameRow = Math.abs(first.top - second.top) < 4;
      const y1 = Math.round((first.top < second.top && !sameRow ? first.bottom : first.top) - container.y);
      const y2 = Math.round((first.top > second.top && !sameRow ? second.bottom : second.top) - container.y);
      const channel = sameRow ? y1 - 10 : Math.round((y1 + y2) / 2);
      setPath(`M${x1} ${y1}V${channel}H${x2}V${y2}`);
    }

    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    observer.observe(source);
    observer.observe(destination);
    return () => observer.disconnect();
  }, [from, to, stage]);

  return path ? (
    <svg className="workshop-handoff-track" aria-hidden="true" focusable="false">
      <path className="workshop-handoff-route" d={path} />
      <path className="workshop-handoff-packet" d={path} pathLength="100" />
    </svg>
  ) : null;
}

export function WorkshopFloor({
  stations, handoff, selectedRole, onSelectRole, lowPower = false,
}: {
  stations: Partial<Record<WorkshopRole, WorkshopStation>>;
  handoff?: WorkshopHandoff | null;
  selectedRole: WorkshopRole | null;
  onSelectRole: (role: WorkshopRole) => void;
  lowPower?: boolean;
}) {
  const stage = useRef<HTMLDivElement>(null);
  const visible = useSyncExternalStore(observePageVisibility, pageVisible, () => true);
  const lowCapacity = typeof navigator !== "undefined" && navigator.hardwareConcurrency > 0 && navigator.hardwareConcurrency < 4;
  const motion = lowPower ? "off" : !visible ? "paused" : lowCapacity ? "light" : "on";
  const activeHandoff = handoff && handoff.from !== handoff.to ? handoff : null;

  return (
    <section className="workshop-floor" aria-label="Agent workshop floor" data-motion={motion}>
      {activeHandoff ? (
        <div className="workshop-handoff" role="group" aria-label="Recorded handoff">
          <span>Handoff</span>
          <strong>{agentRoles[activeHandoff.from].title}</strong>
          <ArrowRight size={14} aria-hidden="true" />
          <span className="sr-only">to</span>
          <strong>{agentRoles[activeHandoff.to].title}</strong>
        </div>
      ) : null}
      <div className="workshop-stage" ref={stage}>
        <ul className="workshop-stations" aria-label="Agent stations">
          {roleOrder.map((role) => (
            <Station key={role} role={role} station={stations[role] ?? idleStation}
              selected={selectedRole === role} onSelectRole={onSelectRole}
              handoff={activeHandoff?.from === role ? "source" : activeHandoff?.to === role ? "destination" : undefined} />
          ))}
        </ul>
        {activeHandoff ? <HandoffTrack key={activeHandoff.id} stage={stage} handoff={activeHandoff} /> : null}
      </div>
    </section>
  );
}
