// Now Playing: a live store fed by the "nowplaying" WebSocket topic, plus an NTP-style
// clock-offset estimate so the progress bar runs locally and in step with the mirror.
//
// Clock sync: send {type:"time.sync", t0}; the server answers {t0, t1, t2}. With t3 = our
// receive time, offset = ((t1 - t0) + (t2 - t3)) / 2 and rtt = (t3 - t0) - (t2 - t1).
// Like NTP's clock filter, the sample with the lowest RTT in a recent window wins (it had
// the least queueing, so its offset is the most trustworthy). The best sample is reported
// back so every client can see each subscriber's link in nowplaying.stats.clients.
import { useEffect, useSyncExternalStore } from "react";
import { api, post } from "./client";
import { onWs, sendWs, subscribeTopic } from "./ws";

export type PlayState = "playing" | "paused" | "stopped";

export interface Track {
  title: string;
  artist: string;
  album: string;
  duration_ms: number | null;
  artwork_url: string | null;
}
export interface Playback {
  state: PlayState;
  position_ms: number;
  anchor_ms: number;
  rate: number;
}
export interface NowPlaying {
  source: "off" | "sim" | "airplay";
  active: boolean;
  track: Track;
  playback: Playback;
  peer: { name: string; address: string; agent: string };
  transport: string;
  controls: boolean;
  version: number;
  server_time_ms: number;
}
export interface ClientLink {
  kind: string;
  id: string;
  rtt_ms: number | null;
  offset_ms: number | null;
  age_s: number;
}
export interface StreamStats {
  at_ms: number;
  transport: string;
  codec: string;
  bitrate_kbps: number | null;
  history_kbps: number[];
  target_kbps: number | null;
  delivery_kbps: number | null;
  rtt_ms: number | null;
  jitter_ms: number | null;
  loss_pct: number | null;
  packets_received: number | null;
  packets_lost: number | null;
  reordered: number | null;
  buffer_ms: number | null;
  underruns: number | null;
  retrans: number | null;
  bytes_received: number | null;
  quality_events: string[];
  clients: ClientLink[];
  note: string;
}
export interface Impairment {
  loss_pct: number;
  burst: boolean;
  latency_ms: number;
  jitter_ms: number;
  bandwidth_kbps: number;
}
export interface LabState {
  preset: string;
  impairment: Impairment;
  presets: Record<string, Impairment>;
  tiers_kbps: number[];
  tier_kbps: number;
  netem: { sent: number; dropped_loss: number; dropped_queue: number };
}
export interface ClockState {
  offset_ms: number | null; // server clock minus ours
  rtt_ms: number | null; // best (lowest) recent round trip
  last_rtt_ms: number | null;
  samples: number;
  delivery_ms: number | null; // smoothed server-send -> our-receive latency of stats events
}
export interface Snapshot {
  state: NowPlaying | null;
  stats: StreamStats | null;
  lab: LabState | null;
  clock: ClockState;
  loaded: boolean;
  error: unknown;
}

let snap: Snapshot = {
  state: null,
  stats: null,
  lab: null,
  clock: { offset_ms: null, rtt_ms: null, last_rtt_ms: null, samples: 0, delivery_ms: null },
  loaded: false,
  error: undefined,
};
const listeners = new Set<() => void>();
function set(patch: Partial<Snapshot>) {
  snap = { ...snap, ...patch };
  listeners.forEach((l) => l());
}

function acceptState(s: NowPlaying) {
  // Stale = lower version AND older server clock; a restarted server resets `version` to 1
  // but its clock keeps moving, so its first state must not be dropped for ever.
  if (snap.state && s.version < snap.state.version && s.source === snap.state.source && s.server_time_ms <= snap.state.server_time_ms) return;
  set({ state: s });
}

// ---- clock -----------------------------------------------------------------

type Sample = { rtt: number; offset: number; at: number };
const WINDOW = 16;
let samples: Sample[] = [];
let lastReport = 0;

function onTimeSync(d: { t0: number; t1: number; t2: number }) {
  const t3 = Date.now();
  const rtt = t3 - d.t0 - (d.t2 - d.t1);
  if (!(rtt >= 0) || rtt > 30000) return;
  const offset = (d.t1 - d.t0 + (d.t2 - t3)) / 2;
  samples = [...samples, { rtt, offset, at: t3 }].slice(-WINDOW);
  const best = samples.reduce((a, b) => (b.rtt < a.rtt ? b : a));
  set({ clock: { ...snap.clock, offset_ms: best.offset, rtt_ms: best.rtt, last_rtt_ms: rtt, samples: samples.length } });
  if (t3 - lastReport > 2000) {
    lastReport = t3;
    sendWs({ type: "time.report", rtt_ms: best.rtt, offset_ms: best.offset });
  }
}

function burst(n = 5) {
  for (let i = 0; i < n; i++) setTimeout(() => sendWs({ type: "time.sync", t0: Date.now() }), i * 120);
}

/** Server time now, by our clock plus the estimated offset. */
export function serverNow(): number {
  return Date.now() + (snap.clock.offset_ms ?? 0);
}

export function positionAt(p: Playback, serverMs: number): number {
  if (p.state !== "playing") return p.position_ms;
  return p.position_ms + Math.max(0, serverMs - p.anchor_ms) * p.rate;
}

// ---- subscription ------------------------------------------------------------

let users = 0;
let teardown: (() => void) | null = null;

async function refresh() {
  try {
    const r = await api<{ state: NowPlaying; stats: StreamStats; lab: LabState | null }>("/api/nowplaying");
    acceptState(r.state);
    set({ stats: snap.stats ?? r.stats, lab: r.lab, loaded: true, error: undefined });
  } catch (e) {
    set({ loaded: true, error: e });
  }
}

function startFeed() {
  const unsub = subscribeTopic("nowplaying");
  const offs = [
    onWs("nowplaying.state", (m) => acceptState(m.data as NowPlaying)),
    onWs("nowplaying.stats", (m) => {
      const s = m.data as StreamStats;
      let delivery = snap.clock.delivery_ms;
      if (snap.clock.offset_ms !== null) {
        const lag = serverNow() - s.at_ms;
        if (lag > -1000 && lag < 60000) delivery = delivery === null ? lag : delivery + (lag - delivery) / 8;
      }
      set({ stats: s, clock: { ...snap.clock, delivery_ms: delivery } });
    }),
    onWs("time.sync", (m) => onTimeSync(m.data as { t0: number; t1: number; t2: number })),
    onWs("connected", () => {
      samples = [];
      burst();
      void refresh();
    }),
    onWs("reconnected", () => {
      samples = []; // a new path may have a different delay
      burst();
      void refresh();
    }),
  ];
  burst();
  const timer = setInterval(() => burst(3), 15000);
  void refresh();
  return () => {
    clearInterval(timer);
    offs.forEach((o) => o());
    unsub();
  };
}

function useFeed() {
  useEffect(() => {
    if (users++ === 0) teardown = startFeed();
    return () => {
      if (--users === 0 && teardown) {
        teardown();
        teardown = null;
      }
    };
  }, []);
}

export function useNowPlaying(): Snapshot {
  useFeed();
  return useSyncExternalStore(
    (cb) => {
      listeners.add(cb);
      return () => listeners.delete(cb);
    },
    () => snap,
  );
}

// ---- actions -----------------------------------------------------------------

export type Control = "play" | "pause" | "toggle" | "next" | "previous" | "seek";

export async function control(action: Control, position_ms?: number): Promise<void> {
  const s = await post<NowPlaying>("/api/nowplaying/control", { action, position_ms });
  acceptState(s);
}

export async function setLab(body: Partial<Impairment> & { preset?: string }): Promise<void> {
  const lab = await post<LabState>("/api/nowplaying/lab", body);
  set({ lab });
}
