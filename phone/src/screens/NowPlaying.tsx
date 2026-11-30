import { useEffect, useRef, useState } from "react";
import { errorMessage } from "../api/client";
import {
  control,
  positionAt,
  serverNow,
  setLab,
  useNowPlaying,
  type Control,
  type Impairment,
  type NowPlaying as NP,
  type StreamStats,
} from "../api/nowplaying";
import { Banner, Loading, LoadError, Nav } from "../components/ui";
import { toast } from "../lib/hooks";
import { navigate } from "../lib/router";
import { DeviceList } from "./Network";

/** Re-render every `ms` while `on` (drives the progress bar from the local clock). */
function useTicker(on: boolean, ms = 250): void {
  const [, setT] = useState(0);
  useEffect(() => {
    if (!on) return;
    const id = setInterval(() => setT((t) => t + 1), ms);
    return () => clearInterval(id);
  }, [on, ms]);
}

/** Run `fn` after `ms` of quiet; `flush` runs it now. Covers assistive tech (VoiceOver, switch
 * control) that changes a range input without any pointer-up or key-up event. */
function useDebounced<A extends unknown[]>(fn: (...a: A) => void, ms = 450) {
  const t = useRef<ReturnType<typeof setTimeout> | null>(null);
  const cb = useRef(fn);
  cb.current = fn;
  useEffect(() => () => { if (t.current) clearTimeout(t.current); }, []);
  const cancel = () => {
    if (t.current) clearTimeout(t.current);
    t.current = null;
  };
  return {
    later: (...a: A) => {
      cancel();
      t.current = setTimeout(() => cb.current(...a), ms);
    },
    now: (...a: A) => {
      cancel();
      cb.current(...a);
    },
    cancel,
  };
}

export function fmtTime(ms: number | null | undefined): string {
  if (ms == null || !isFinite(ms) || ms < 0) return "–:––";
  const s = Math.floor(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function fmt(v: number | null | undefined, digits = 0): string {
  if (v == null || !isFinite(v)) return "—";
  return v.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits });
}

const PRESET_LABEL: Record<string, string> = {
  lan: "LAN",
  far_wifi: "Far Wi-Fi",
  congested: "Congested",
  lossy: "Lossy",
  edge: "Edge",
};

export function Artwork({ url, title, size }: { url: string | null; title: string; size?: number }) {
  const [broken, setBroken] = useState(false);
  useEffect(() => setBroken(false), [url]);
  const style = size ? { width: size, height: size } : undefined;
  if (!url || broken)
    return (
      <div className="np-art np-art-empty" style={style} aria-label={title ? `${title} artwork` : "No artwork"} role="img">
        ♪
      </div>
    );
  return <img className="np-art" style={style} src={url} alt={title ? `${title} artwork` : "Artwork"} onError={() => setBroken(true)} />;
}

const I = {
  play: (
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden>
      <path d="M7 4.5v15a1 1 0 0 0 1.5.86l12.5-7.5a1 1 0 0 0 0-1.72L8.5 3.64A1 1 0 0 0 7 4.5z" />
    </svg>
  ),
  pause: (
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden>
      <rect x="5.5" y="4" width="4.5" height="16" rx="1.2" />
      <rect x="14" y="4" width="4.5" height="16" rx="1.2" />
    </svg>
  ),
  next: (
    <svg viewBox="0 0 28 24" fill="currentColor" aria-hidden>
      <path d="M2 5.2v13.6a.9.9 0 0 0 1.37.77L13 13.2v5.6a.9.9 0 0 0 1.37.77l10.3-6.8a.9.9 0 0 0 0-1.54l-10.3-6.8A.9.9 0 0 0 13 5.2v5.6L3.37 4.43A.9.9 0 0 0 2 5.2z" />
    </svg>
  ),
};

function Transport({ np, busy, act }: { np: NP; busy: boolean; act: (c: Control) => void }) {
  const playing = np.playback.state === "playing";
  return (
    <div className="np-transport" role="group" aria-label="Playback controls">
      <button className="np-btn" aria-label="Previous track" aria-disabled={busy} onClick={() => !busy && act("previous")}>
        <span style={{ transform: "scaleX(-1)", display: "inline-flex" }}>{I.next}</span>
      </button>
      <button className="np-btn np-btn-main" aria-label={playing ? "Pause" : "Play"} aria-disabled={busy} onClick={() => !busy && act("toggle")}>
        {playing ? I.pause : I.play}
      </button>
      <button className="np-btn" aria-label="Next track" aria-disabled={busy} onClick={() => !busy && act("next")}>
        {I.next}
      </button>
    </div>
  );
}

function Scrubber({ np, canSeek, onSeek }: { np: NP; canSeek: boolean; onSeek: (ms: number) => void }) {
  const dur = np.track.duration_ms ?? 0;
  const [drag, setDrag] = useState<number | null>(null);
  const live = Math.min(positionAt(np.playback, serverNow()), dur || Infinity);
  const pos = drag ?? live;
  const pct = dur > 0 ? Math.min(100, (pos / dur) * 100) : 0;
  // Keep showing the dragged-to value until the server confirms (a new playback anchor), so
  // the thumb does not snap back to the old position for a round trip.
  const anchor = np.playback.anchor_ms;
  const fallback = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearFallback = () => {
    if (fallback.current) clearTimeout(fallback.current);
    fallback.current = null;
  };
  useEffect(() => {
    clearFallback();
    setDrag(null);
  }, [anchor, np.track.title]);
  useEffect(() => clearFallback, []);
  const seek = useDebounced((ms: number) => {
    onSeek(ms);
    clearFallback();
    fallback.current = setTimeout(() => setDrag(null), 2500); // if the server never confirms
  });
  return (
    <div className="np-scrub">
      <input
        type="range"
        min={0}
        max={Math.max(1, dur)}
        step={1000}
        value={Math.min(pos, Math.max(1, dur))}
        disabled={!canSeek || dur <= 0}
        aria-label="Playback position"
        aria-valuetext={`${fmtTime(pos)} of ${fmtTime(dur)}`}
        style={{ ["--pct" as string]: `${pct}%` }}
        onChange={(e) => {
          const v = Number(e.target.value);
          clearFallback(); // a new drag must not be cleared by an older seek's timer
          setDrag(v);
          seek.later(v);
        }}
        onPointerUp={(e) => drag !== null && seek.now(Number((e.target as HTMLInputElement).value))}
        onKeyUp={(e) => e.key.startsWith("Arrow") || e.key === "Home" || e.key === "End" || e.key.startsWith("Page") ? seek.now(Number((e.target as HTMLInputElement).value)) : undefined}
        onPointerCancel={() => { seek.cancel(); setDrag(null); }}
      />
      <div className="np-times">
        <span>{fmtTime(pos)}</span>
        <span>{dur > 0 ? `-${fmtTime(Math.max(0, dur - pos))}` : "–:––"}</span>
      </div>
    </div>
  );
}

/** Bitrate history as an SVG sparkline, with the sender's target as a dashed line. */
export function Sparkline({ data, target, height = 64 }: { data: number[]; target?: number | null; height?: number }) {
  const w = 300;
  const max = Math.max(1, ...data, target ?? 0) * 1.15;
  const n = Math.max(2, data.length);
  const pts = data.map((v, i) => `${((i / (n - 1)) * w).toFixed(1)},${(height - (v / max) * height).toFixed(1)}`);
  const area = pts.length ? `0,${height} ${pts.join(" ")} ${(((data.length - 1) / (n - 1)) * w).toFixed(1)},${height}` : "";
  return (
    <svg className="np-spark" viewBox={`0 0 ${w} ${height}`} preserveAspectRatio="none" role="img" aria-label={`Bitrate history, last ${data.length} seconds`}>
      {target ? <line x1="0" x2={w} y1={height - (target / max) * height} y2={height - (target / max) * height} className="np-spark-target" /> : null}
      {area && <polygon points={area} className="np-spark-area" />}
      {pts.length > 1 && <polyline points={pts.join(" ")} className="np-spark-line" />}
    </svg>
  );
}

type Tone = "ok" | "warn" | "bad" | undefined;
function tone(v: number | null | undefined, warn: number, bad: number): Tone {
  if (v == null) return undefined;
  return v >= bad ? "bad" : v >= warn ? "warn" : "ok";
}

const TONE_TEXT = { warn: "Elevated", bad: "Poor" } as const;

function Stat({ label, value, unit, t, hint }: { label: string; value: string; unit?: string; t?: Tone; hint: string }) {
  return (
    <div className={`np-stat ${t ? `tone-${t}` : ""}`} title={hint}>
      <div className="np-stat-label">
        {label}
        {t && t !== "ok" && <span className="np-stat-flag"> · {TONE_TEXT[t]}</span>}
      </div>
      <div className="np-stat-value">
        {value}
        {unit && value !== "—" && <span className="np-stat-unit"> {unit}</span>}
      </div>
    </div>
  );
}

function StreamPanel({ s, airplay }: { s: StreamStats; airplay: boolean }) {
  return (
    <>
      <div className="card pad">
        <div className="row-between">
          <div>
            <div className="np-big">
              {fmt(s.bitrate_kbps)} <span className="np-stat-unit">kbps</span>
            </div>
            <div className="tiny">{airplay ? "Measured from kernel TCP byte counters" : "Measured at the receiver, last 1 s"}</div>
          </div>
          {s.target_kbps != null && (
            <div className="np-pill" aria-label={`Sender target ${s.target_kbps} kilobits per second`}>
              target {fmt(s.target_kbps)}
            </div>
          )}
        </div>
        <Sparkline data={s.history_kbps} target={s.target_kbps} />
      </div>
      <div className="np-grid mt">
        <Stat label="Round trip" value={fmt(s.rtt_ms, 1)} unit="ms" t={tone(s.rtt_ms, 80, 200)} hint={airplay ? "Kernel smoothed RTT of the AirPlay TCP connection" : "RTCP-style: receiver echoes the sender's timestamp"} />
        <Stat label={airplay ? "RTT variance" : "Jitter"} value={fmt(s.jitter_ms, 1)} unit="ms" t={tone(s.jitter_ms, 20, 50)} hint="RFC 3550 interarrival jitter: smoothed change in packet transit time" />
        <Stat label="Loss" value={fmt(s.loss_pct, 1)} unit="%" t={tone(s.loss_pct, 1, 5)} hint="Packets missing in the last report interval (expected − received)" />
        <Stat label="Buffer" value={fmt(s.buffer_ms)} unit="ms" t={s.buffer_ms == null ? undefined : s.buffer_ms < 120 ? "bad" : s.buffer_ms < 200 ? "warn" : "ok"} hint="Audio received ahead of the playout point. Zero means an audible stall" />
        {airplay ? (
          <>
            <Stat label="Retransmits" value={fmt(s.retrans)} hint="TCP segments the sender had to resend" />
            <Stat label="Link estimate" value={fmt(s.delivery_kbps)} unit="kbps" hint="Kernel delivery-rate estimate for the connection" />
          </>
        ) : (
          <>
            <Stat label="Packets" value={fmt(s.packets_received)} hint="Datagrams received this session" />
            <Stat label="Lost · reordered" value={`${fmt(s.packets_lost)} · ${fmt(s.reordered)}`} hint="Cumulative lost (from sequence gaps) and late arrivals" />
            <Stat label="Stalls" value={fmt(s.underruns)} t={s.underruns ? "warn" : "ok"} hint="Times the playout buffer ran dry" />
          </>
        )}
      </div>
      {s.quality_events.length > 0 && (
        <>
          <div className="section-title">Adaptive bitrate</div>
          <div className="list">
            {[...s.quality_events].reverse().map((e, i) => (
              <div className="list-row small" key={`${i}-${e}`}>
                <span className="mono" style={{ wordBreak: "normal" }}>
                  {e}
                </span>
              </div>
            ))}
          </div>
        </>
      )}
    </>
  );
}

function Slider({ label, unit, value, min, max, step, onChange }: { label: string; unit: string; value: number; min: number; max: number; step: number; onChange: (v: number) => void }) {
  const [v, setV] = useState(value);
  const editing = useRef(false);
  useEffect(() => {
    if (!editing.current) setV(value);
  }, [value]);
  const commit = useDebounced((n: number) => {
    editing.current = false;
    onChange(n);
  });
  const id = `lab-${label.replace(/\W+/g, "-").toLowerCase()}`;
  const text = v === 0 && unit === "kbps" ? "unlimited" : `${v} ${unit}`;
  return (
    <div className="np-slider">
      <div className="row-between small">
        <label htmlFor={id}>{label}</label>
        <span className="muted np-slider-val" aria-hidden>
          {text}
        </span>
      </div>
      <input
        id={id}
        type="range"
        min={min}
        max={max}
        step={step}
        value={v}
        aria-valuetext={text}
        onChange={(e) => {
          editing.current = true;
          setV(Number(e.target.value));
          commit.later(Number(e.target.value));
        }}
        onPointerUp={(e) => editing.current && commit.now(Number((e.target as HTMLInputElement).value))}
        onKeyUp={(e) => editing.current && commit.now(Number((e.target as HTMLInputElement).value))}
        onPointerCancel={() => {
          commit.cancel();
          editing.current = false;
          setV(value);
        }}
      />
    </div>
  );
}

function Lab({ lab, apply }: { lab: NonNullable<ReturnType<typeof useNowPlaying>["lab"]>; apply: (b: Partial<Impairment> & { preset?: string }) => void }) {
  const imp = lab.impairment;
  return (
    <>
      <div className="section-title">Network lab</div>
      <div className="card pad">
        <p className="small muted" style={{ marginTop: 0 }}>
          The simulated stream crosses a real UDP socket through an emulated link. Make the link worse and watch the measurements and the bitrate react.
        </p>
        <div
          className="segmented np-presets"
          role="radiogroup"
          aria-label="Link preset"
          onKeyDown={(e) => {
            const keys = Object.keys(lab.presets);
            const d = e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : e.key === "ArrowLeft" || e.key === "ArrowUp" ? -1 : 0;
            if (!d || !keys.length) return;
            e.preventDefault();
            const next = keys[(Math.max(0, keys.indexOf(lab.preset)) + d + keys.length) % keys.length];
            apply({ preset: next });
            (e.currentTarget.querySelector(`[data-p="${next}"]`) as HTMLElement | null)?.focus();
          }}
        >
          {Object.keys(lab.presets).map((p) => (
            <button key={p} data-p={p} role="radio" aria-checked={lab.preset === p} tabIndex={lab.preset === p || (!(lab.preset in lab.presets) && p === Object.keys(lab.presets)[0]) ? 0 : -1} className={lab.preset === p ? "on" : ""} onClick={() => apply({ preset: p })}>
              {PRESET_LABEL[p] ?? p}
            </button>
          ))}
        </div>
        <Slider label="Packet loss" unit="%" value={imp.loss_pct} min={0} max={30} step={0.5} onChange={(v) => apply({ loss_pct: v })} />
        <Slider label="Latency" unit="ms" value={imp.latency_ms} min={0} max={400} step={5} onChange={(v) => apply({ latency_ms: v })} />
        <Slider label="Jitter" unit="ms" value={imp.jitter_ms} min={0} max={150} step={1} onChange={(v) => apply({ jitter_ms: v })} />
        <Slider label="Bandwidth cap" unit="kbps" value={imp.bandwidth_kbps} min={0} max={500} step={10} onChange={(v) => apply({ bandwidth_kbps: v })} />
        <label className="row small np-check">
          <input type="checkbox" checked={imp.burst} onChange={(e) => apply({ burst: e.target.checked })} />
          Bursty loss (Gilbert-Elliott)
        </label>
        <div className="tiny mt">
          Sent {fmt(lab.netem.sent)} · dropped by loss {fmt(lab.netem.dropped_loss)} · dropped by full queue {fmt(lab.netem.dropped_queue)}
        </div>
      </div>
    </>
  );
}

function Links({ s, clock }: { s: StreamStats | null; clock: ReturnType<typeof useNowPlaying>["clock"] }) {
  return (
    <>
      <div className="section-title">Clock sync &amp; devices</div>
      <div className="card pad small np-clock">
        <div className="kv">
          <span className="muted">This phone ↔ mirror</span>
          <span>
            RTT {clock.rtt_ms == null ? "—" : `${fmt(clock.rtt_ms, 1)} ms`} · offset {clock.offset_ms == null ? "—" : `${clock.offset_ms >= 0 ? "+" : ""}${fmt(clock.offset_ms, 1)}`} ms
          </span>
          <span className="muted">Event delivery</span>
          <span>{clock.delivery_ms == null ? "—" : `${fmt(clock.delivery_ms, 1)} ms`} server → screen</span>
        </div>
        <p className="tiny" style={{ marginBottom: 0 }}>
          NTP-style: the lowest-RTT of the last {clock.samples || 0} probes sets the offset, so the progress bar here runs on the mirror&apos;s clock.
        </p>
      </div>
      {s && s.clients.length > 0 && (
        <div className="mt">
          <DeviceList devices={s.clients} />
        </div>
      )}
    </>
  );
}

export function NowPlayingScreen() {
  const { state: np, stats, lab, clock, loaded, error } = useNowPlaying();
  const [busy, setBusy] = useState(false);
  useTicker(np?.playback.state === "playing");

  const act = async (c: Control, pos?: number) => {
    setBusy(true);
    try {
      await control(c, pos);
    } catch (e) {
      toast({ text: errorMessage(e), kind: "error" });
    } finally {
      setBusy(false);
    }
  };
  const apply = async (b: Partial<Impairment> & { preset?: string }) => {
    try {
      await setLab(b);
    } catch (e) {
      toast({ text: errorMessage(e), kind: "error" });
    }
  };

  let body: React.ReactNode;
  if (!loaded && !np) body = <Loading />;
  else if (error && !np) body = <LoadError error={error} retry={() => location.reload()} />;
  else if (!np || np.source === "off")
    body = <Banner kind="info">Now Playing is turned off on the mirror (NOWPLAYING_SOURCE=off).</Banner>;
  else if (!np.active)
    body = (
      <div className="np-idle">
        <Artwork url={null} title="" size={160} />
        <h2>Nothing playing</h2>
        <p className="muted small">
          {np.source === "airplay"
            ? "On your iPhone, open Control Center → AirPlay and pick the mirror. Anything you play will show here and on the mirror."
            : np.source === "spotify"
              ? stats?.note && /sign|expired/i.test(stats.note)
                ? `${stats.note}. Sign in from the Pi (see the Now Playing README).`
                : "Play something on Spotify, on any device. It shows here and on the mirror while you're at it; the sound stays on your phone."
              : "The stream lab is stopped."}
        </p>
      </div>
    );
  else
    body = (
      <>
        <div className="np-hero">
          <Artwork url={np.track.artwork_url} title={np.track.title} />
          <div className="np-meta">
            <div className="np-title ellipsis">{np.track.title || "Unknown title"}</div>
            <div className="np-artist ellipsis">{[np.track.artist, np.track.album].filter(Boolean).join(" — ") || "Unknown artist"}</div>
          </div>
          <Scrubber np={np} canSeek={np.controls && !busy} onSeek={(ms) => void act("seek", ms)} />
          {np.controls ? <Transport np={np} busy={busy} act={(c) => void act(c)} /> : <p className="tiny center">Control playback from the app on your phone.</p>}
          <div className="np-route">
            <span className={`state-dot ${np.playback.state === "playing" ? "live" : ""}`} aria-hidden />
            {np.source === "spotify" ? `${np.peer.name || "Spotify"} · ${np.transport}` : `${np.peer.name || "Unknown device"} → Mirror · ${np.transport}`}
          </div>
        </div>
        <div className="section-title">{np.source === "spotify" ? "Spotify" : "Stream"}</div>
        {np.source === "spotify" ? (
          <div className="np-grid">
            <Stat label="API round trip" value={fmt(stats?.rtt_ms, 0)} unit="ms" t={tone(stats?.rtt_ms, 300, 1000)} hint="Time for the mirror's last request to Spotify's Web API" />
            <Stat label="Playing on" value={np.peer.name || "—"} hint="The device Spotify reports as playing" />
          </div>
        ) : stats ? (
          <StreamPanel s={stats} airplay={np.source === "airplay"} />
        ) : (
          <div className="card pad muted small">Waiting for the first measurement…</div>
        )}
        {stats?.note && <div className="tiny mt">{stats.note}</div>}
      </>
    );

  return (
    <div className="page">
      <Nav title="Now Playing" backTo="/more" />
      {body}
      {np?.source === "sim" && lab && <Lab lab={lab} apply={(b) => void apply(b)} />}
      {np && np.source !== "off" && <Links s={stats} clock={clock} />}
      {np?.source === "sim" && (
        <p className="tiny center mt">
          Simulated source (NOWPLAYING_SOURCE=sim). On the Pi, AirPlay from your iPhone replaces it.
        </p>
      )}
    </div>
  );
}

/** Compact bar for the Today screen; renders nothing unless something is playing. */
export function MiniPlayer() {
  const { state: np } = useNowPlaying();
  useTicker(np?.playback.state === "playing", 1000);
  if (!np || !np.active) return null;
  const dur = np.track.duration_ms ?? 0;
  const pct = dur > 0 ? Math.min(100, (positionAt(np.playback, serverNow()) / dur) * 100) : 0;
  return (
    <button className="card np-mini" onClick={() => navigate("/nowplaying")} aria-label={`${np.playback.state === "playing" ? "Now playing" : "Paused"}: ${np.track.title || "Unknown title"}${np.track.artist ? ` by ${np.track.artist}` : ""}. Open player`}>
      <Artwork url={np.track.artwork_url} title={np.track.title} size={44} />
      <span className="grow" style={{ minWidth: 0, textAlign: "left" }}>
        <span className="ellipsis" style={{ display: "block", fontWeight: 600 }}>
          {np.track.title || "Unknown title"}
        </span>
        <span className="ellipsis small muted" style={{ display: "block" }}>
          {np.track.artist ? `${np.track.artist} · ` : ""}on the mirror
        </span>
      </span>
      <span className="tiny" aria-hidden>
        {np.playback.state === "playing" ? "▶︎" : "❚❚"}
      </span>
      <span className="np-mini-bar" style={{ width: `${pct}%` }} aria-hidden />
    </button>
  );
}
