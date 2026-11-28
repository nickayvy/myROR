// Network panel store: the mirror's interface bandwidth (topic "netmon") and the health of
// every connected device, plus this phone's own view of the mirror from heartbeat acks.
import { useEffect, useSyncExternalStore } from "react";
import { PhiAccrual, verdict, type Health } from "../lib/phi";
import { api } from "./client";
import { onSilence, onWs, silentUntilMs, subscribeTopic } from "./ws";

export type DeviceState = "alive" | "suspect" | "down" | "left" | "connected" | "idle";
export interface DeviceHealth {
  id: string;
  kind: "mirror" | "phone" | "source";
  name: string;
  state: DeviceState;
  phi: number | null;
  last_heard_ms: number | null;
  interval_ms: number | null;
  interval_std_ms: number | null;
  beats: number;
  rtt_ms: number | null;
  offset_ms: number | null;
  since_ms: number;
}
export interface NetSample {
  t: number;
  iface: string | null;
  rx_kbps: number;
  tx_kbps: number;
  rx_pps: number;
  tx_pps: number;
  errors: number;
  wifi: { link_quality: number | null; signal_dbm: number | null } | null;
}
interface Snapshot {
  iface: string | null;
  history: NetSample[];
  devices: DeviceHealth[];
  note: string;
}
export interface MirrorLink {
  state: Health | "unknown";
  phi: number;
  rtt_ms: number | null;
  offset_ms: number;
  myId: string | null;
}
export interface NetState {
  samples: NetSample[];
  devices: DeviceHealth[];
  iface: string | null;
  note: string;
  link: MirrorLink;
  silentUntil: number;
  loaded: boolean;
}

const KEEP_MS = 125_000;
let st: NetState = {
  samples: [],
  devices: [],
  iface: null,
  note: "",
  link: { state: "unknown", phi: 0, rtt_ms: null, offset_ms: 0, myId: null },
  silentUntil: 0,
  loaded: false,
};
const subs = new Set<() => void>();
function set(p: Partial<NetState>) {
  st = { ...st, ...p };
  subs.forEach((s) => s());
}

let detector = new PhiAccrual(2000);

function trim(samples: NetSample[]): NetSample[] {
  const newest = samples.length ? samples[samples.length - 1].t : 0;
  return samples.filter((s) => newest - s.t <= KEEP_MS);
}

function start(): () => void {
  const unsub = subscribeTopic("netmon");
  const offs = [
    onWs("netmon.snapshot", (m) => {
      const d = m.data as Snapshot;
      set({ samples: trim(d.history), devices: d.devices, iface: d.iface, note: d.note, loaded: true });
    }),
    onWs("netmon.sample", (m) => {
      const d = m.data as NetSample & { devices: DeviceHealth[] };
      set({ samples: trim([...st.samples, d]), devices: d.devices, iface: d.iface });
    }),
    onWs("netmon.devices", (m) => set({ devices: m.data as DeviceHealth[] })),
    onWs("heartbeat.ack", (m) => {
      const d = m.data as { t: number | null; server_ms: number; id: string };
      const t3 = Date.now();
      detector.heartbeat(t3);
      const rtt = typeof d.t === "number" ? Math.max(0, t3 - d.t) : st.link.rtt_ms;
      const offset = typeof d.t === "number" ? d.server_ms - (d.t + t3) / 2 : st.link.offset_ms;
      set({ link: { state: "alive", phi: detector.phi(t3), rtt_ms: rtt, offset_ms: offset, myId: d.id } });
    }),
    onWs("reconnected", () => {
      detector = new PhiAccrual(2000); // new connection, new rhythm
    }),
    onSilence(() => set({ silentUntil: silentUntilMs() })),
  ];
  // Judge the mirror between acks (4 Hz), like the server does for us.
  const judge = setInterval(() => {
    if (detector.last === null) return;
    const phi = detector.phi(Date.now());
    const state = Date.now() < st.silentUntil ? st.link.state : verdict(phi);
    if (Math.abs(phi - st.link.phi) > 0.05 || state !== st.link.state) set({ link: { ...st.link, phi, state } });
  }, 250);
  api<Snapshot>("/api/netmon")
    .then((d) => {
      if (!st.loaded) set({ samples: trim(d.history), devices: d.devices, iface: d.iface, note: d.note, loaded: true });
    })
    .catch(() => set({ loaded: true }));
  return () => {
    clearInterval(judge);
    offs.forEach((o) => o());
    unsub();
  };
}

let users = 0;
let stop: (() => void) | null = null;
export function useNetmon(): NetState {
  useEffect(() => {
    if (users++ === 0) stop = start();
    return () => {
      if (--users === 0 && stop) {
        stop();
        stop = null;
      }
    };
  }, []);
  return useSyncExternalStore(
    (cb) => {
      subs.add(cb);
      return () => subs.delete(cb);
    },
    () => st,
  );
}
