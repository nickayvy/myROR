import { useEffect, useState } from "react";
import { useNetmon, type DeviceHealth, type NetSample } from "../api/netmon";
import { goSilent } from "../api/ws";
import { Nav } from "../components/ui";

export function fmtRate(kbps: number | null | undefined): string {
  if (kbps == null || !isFinite(kbps)) return "—";
  if (kbps < 1) return `${Math.round(kbps * 1000)} bps`;
  if (kbps < 1000) return `${kbps < 10 ? kbps.toFixed(1) : Math.round(kbps)} Kbps`;
  const m = kbps / 1000;
  return `${m < 10 ? m.toFixed(1) : Math.round(m)} Mbps`;
}

function niceMax(v: number): number {
  const x = Math.max(50, v * 1.15);
  const p = 10 ** Math.floor(Math.log10(x));
  for (const m of [1, 2, 5, 10]) if (x <= m * p) return m * p;
  return 10 * p;
}

/** Re-render every `ms` while `on` (default true); the interval is cleared on unmount or when off. */
function useNow(ms: number, on = true): number {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!on) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(id);
  }, [ms, on]);
  return now;
}

/** Task-Manager-style throughput chart: receive solid + filled, send dashed, 60 s window
 * scrolling with time, grid columns every 10 s that move with the data. */
export function BandwidthChart({ samples, offset, span = 60_000 }: { samples: NetSample[]; offset: number; span?: number }) {
  const reduced = typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;
  const tick = useNow(reduced ? 1000 : 250);
  const W = 320;
  const H = 120;
  const now = tick + offset - 1000; // server clock, one sample behind so points slide in
  const x = (t: number) => W - ((now - t) / span) * W;
  const vis = samples.filter((s) => now - s.t <= span + 2000);
  const peak = vis.reduce((m, s) => (s.t > now || now - s.t > span ? m : Math.max(m, s.rx_kbps, s.tx_kbps)), 0);
  const max = niceMax(peak);
  const y = (v: number) => H - 3 - (Math.min(v, max * 1.05) / max) * (H - 6); // 3 units clear of the frame
  // a gap longer than 2.5 s (nobody was watching, API down) is a break, not a straight line
  const segs: NetSample[][] = [];
  vis.forEach((s, i) => {
    if (i && s.t - vis[i - 1].t <= 2500) segs[segs.length - 1].push(s);
    else segs.push([s]);
  });
  const lines = segs.filter((g) => g.length > 1);
  const pts = (g: NetSample[], k: "rx_kbps" | "tx_kbps") => g.map((s) => `${x(s.t).toFixed(1)},${y(s[k]).toFixed(1)}`).join(" ");
  const areaOf = (g: NetSample[]) => `${x(g[0].t).toFixed(1)},${H} ${pts(g, "rx_kbps")} ${x(g[g.length - 1].t).toFixed(1)},${H}`;
  const idle = vis.length > 0 && peak < 1;
  const cols: number[] = [];
  for (let t = Math.floor(now / 10000) * 10000; now - t <= span; t -= 10000) cols.push(x(t));
  const last = vis[vis.length - 1];
  const nowText = last ? `Now receiving ${fmtRate(last.rx_kbps)}, sending ${fmtRate(last.tx_kbps)}.` : "No data yet.";
  return (
    <div className="nm-chart">
      <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={`Network throughput, last 60 seconds. ${nowText} Scale ${fmtRate(max)}.`}>
        {[1, 2, 3].map((i) => (
          <line key={`r${i}`} x1="0" x2={W} y1={(H * i) / 4} y2={(H * i) / 4} className="nm-grid" />
        ))}
        {cols.map((c) => (
          <line key={`c${c.toFixed(0)}`} x1={c} x2={c} y1="0" y2={H} className="nm-grid" />
        ))}
        {lines.map((g) => (
          <polygon key={`a${g[0].t}`} points={areaOf(g)} className="nm-rx-area" />
        ))}
        {lines.map((g) => (
          <polyline key={`r${g[0].t}`} points={pts(g, "rx_kbps")} className="nm-rx" />
        ))}
        {lines.map((g) => (
          <polyline key={`t${g[0].t}`} points={pts(g, "tx_kbps")} className="nm-tx" />
        ))}
        <rect x="0.5" y="0.5" width={W - 1} height={H - 1} className="nm-frame" />
      </svg>
      {idle && (
        <span className="nm-idle" aria-hidden>
          Idle · no traffic
        </span>
      )}
      <span className="nm-ymax" aria-hidden>
        {fmtRate(max)}
      </span>
      <span className="nm-span" aria-hidden>
        60 seconds
      </span>
    </div>
  );
}

const STATE_TEXT: Record<DeviceHealth["state"], string> = {
  alive: "Alive",
  suspect: "Suspect",
  down: "Down",
  left: "Left",
  connected: "No heartbeat",
  idle: "Paused",
};

function detail(d: DeviceHealth): string {
  const bits: string[] = [];
  if (d.state === "left") bits.push("closed the connection");
  else if ((d.state === "suspect" || d.state === "down") && d.last_heard_ms != null) bits.push(`silent ${(d.last_heard_ms / 1000).toFixed(1)} s`);
  else if (d.interval_ms != null && d.state === "alive") bits.push(`every ${(d.interval_ms / 1000).toFixed(1)} s ± ${Math.round(d.interval_std_ms ?? 0)} ms`);
  if (d.phi != null && d.state !== "left" && d.state !== "idle") bits.push(`φ ${d.phi < 10 ? d.phi.toFixed(1) : Math.round(d.phi)}`);
  if (d.rtt_ms != null && d.state === "alive") bits.push(`${d.rtt_ms.toFixed(1)} ms RTT`);
  return bits.join(" · ");
}

/** Device rows with a dot that pulses on every heartbeat the server received. */
export function DeviceList({ devices, myId }: { devices: DeviceHealth[]; myId?: string | null }) {
  if (!devices.length) return <div className="card pad muted small">No devices connected.</div>;
  return (
    <ul className="list nm-devices" aria-label="Connected devices">
      {devices.map((d) => (
        <li key={d.id} className={`list-row nm-dev st-${d.state}`}>
          <span key={d.beats} className="nm-dot" aria-hidden />
          <span className="grow" style={{ minWidth: 0 }}>
            <span className="ellipsis" style={{ display: "block", fontWeight: 600 }}>
              {d.name}
              {d.id === myId && <span className="tiny"> · this phone</span>}
              {d.kind === "source" && <span className="tiny"> · audio source</span>}
            </span>
            <span className="tiny ellipsis" style={{ display: "block" }}>
              {detail(d) || " "}
            </span>
          </span>
          <span className={`nm-state st-${d.state}`}>{STATE_TEXT[d.state]}</span>
        </li>
      ))}
    </ul>
  );
}

function SilenceDemo({ until }: { until: number }) {
  const active = until > Date.now();
  const now = useNow(250, active);
  const left = Math.max(0, until - now);
  return (
    <div className="card pad">
      <div className="row-between">
        <div className="grow">
          <div style={{ fontWeight: 600 }}>Failure detection demo</div>
          <div className="small muted">Stop this phone&apos;s heartbeats for 15 s without disconnecting. Watch the mirror mark it suspect, then down, then alive again.</div>
        </div>
      </div>
      <button className="btn tinted block mt" aria-disabled={left > 0} onClick={() => left <= 0 && goSilent(15_000)}>
        {left > 0 ? `Silent… ${Math.ceil(left / 1000)} s` : "Go silent for 15 s"}
      </button>
      <div className="sr-only" role="status">
        {left > 0 ? "This phone has stopped sending heartbeats." : ""}
      </div>
    </div>
  );
}

export function NetworkScreen() {
  const n = useNetmon();
  const last = n.samples[n.samples.length - 1];
  const wifi = last?.wifi;
  const mirror = n.link;
  const clock = useNow(250, n.silentUntil > Date.now());
  const silent = n.silentUntil > clock;
  return (
    <div className="page">
      <Nav title="Network" backTo="/settings" />
      <div className="row-between nm-head">
        <span className="section-title" style={{ margin: 0 }}>
          Mirror bandwidth
        </span>
        <span className="tiny">{[n.iface, wifi?.signal_dbm != null ? `Wi-Fi ${Math.round(wifi.signal_dbm)} dBm` : null].filter(Boolean).join(" · ")}</span>
      </div>
      <div className="card pad">
        <div className="nm-rates">
          <div>
            <div className="nm-key rx">Receive</div>
            <div className="nm-val">{fmtRate(last?.rx_kbps)}</div>
          </div>
          <div>
            <div className="nm-key tx">Send</div>
            <div className="nm-val">{fmtRate(last?.tx_kbps)}</div>
          </div>
          <div>
            <div className="nm-key">Packets/s</div>
            <div className="nm-val">{last ? `${Math.round(last.rx_pps)} / ${Math.round(last.tx_pps)}` : "—"}</div>
          </div>
        </div>
        <BandwidthChart samples={n.samples} offset={mirror.offset_ms} />
        <div className="tiny mt">
          From the Pi&apos;s kernel interface counters (/proc/net/dev), once a second.
          {n.note && ` ${n.note}`}
        </div>
      </div>

      <div className="section-title">Heartbeats</div>
      <div className="card pad small nm-mirror">
        <span className={`nm-dot st-${silent || mirror.state === "unknown" ? "connected" : mirror.state}`} aria-hidden />
        <span className="grow">
          Mirror as seen from this phone: <b>{silent ? "not judged while silent" : mirror.state === "unknown" ? "waiting" : STATE_TEXT[mirror.state]}</b>
        </span>
        <span className="muted">
          {mirror.rtt_ms != null ? `${mirror.rtt_ms.toFixed(0)} ms` : "—"} · φ {silent || !isFinite(mirror.phi) ? "—" : mirror.phi < 10 ? mirror.phi.toFixed(1) : Math.round(mirror.phi)}
        </span>
      </div>
      <div className="mt">
        <DeviceList devices={n.devices} myId={mirror.myId} />
      </div>
      <p className="tiny mt">
        Every screen sends a heartbeat every 2 s. The mirror runs a φ-accrual failure detector on each: suspicion grows with how unlikely the silence is, given that device&apos;s own rhythm. φ 1 = suspect, φ 8 = down. A clean disconnect shows as Left.
      </p>
      <div className="mt">
        <SilenceDemo until={n.silentUntil} />
      </div>
    </div>
  );
}
