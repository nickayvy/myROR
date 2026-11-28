// WebSocket to /ws. The first message is {"type":"auth","token":...}; the server answers
// "hello". Reconnects with exponential backoff (1 s .. 30 s, jittered), immediately when the
// page becomes visible or the network comes back, and emits "reconnected" so screens refetch.
import { getToken } from "./client";
import type { WsMessage } from "./types";

export type WsStatus = "connecting" | "open" | "closed";
type Handler = (msg: WsMessage) => void;

const handlers = new Map<string, Set<Handler>>();
const statusListeners = new Set<(s: WsStatus) => void>();
let socket: WebSocket | null = null;
let status: WsStatus = "closed";
let attempt = 0;
let retryTimer: ReturnType<typeof setTimeout> | undefined;
let pingTimer: ReturnType<typeof setInterval> | undefined;
let started = false;
let everOpened = false;
// Topic subscriptions (refcounted). High-rate events (nowplaying.*) are only sent to
// sockets that subscribed; every (re)connect re-sends the current set.
const topics = new Map<string, number>();
// Heartbeats for the mirror's network panel: every 2 s while the socket is open. The
// server answers "heartbeat.ack" (handled in api/netmon.ts). silentUntil lets the user
// demo failure detection: heartbeats stop but the socket stays open.
const HEARTBEAT_MS = 2000;
let beatTimer: ReturnType<typeof setInterval> | undefined;
let beatSeq = 0;
let silentUntil = 0;
const silenceListeners = new Set<() => void>();

function beat() {
  if (Date.now() < silentUntil) return;
  if (socket && socket.readyState === WebSocket.OPEN && status === "open") {
    socket.send(JSON.stringify({ type: "heartbeat", seq: ++beatSeq, t: Date.now() }));
  }
}

/** Stop sending heartbeats for `ms` without closing the socket (failure-detection demo). */
export function goSilent(ms: number): void {
  silentUntil = Date.now() + ms;
  silenceListeners.forEach((l) => l());
  setTimeout(() => {
    beat();
    silenceListeners.forEach((l) => l());
  }, ms + 10);
}
export function silentUntilMs(): number {
  return silentUntil;
}
export function onSilence(l: () => void): () => void {
  silenceListeners.add(l);
  return () => silenceListeners.delete(l);
}

function setStatus(s: WsStatus) {
  status = s;
  statusListeners.forEach((l) => l(s));
}
export function wsStatus(): WsStatus {
  return status;
}
export function onWsStatus(l: (s: WsStatus) => void): () => void {
  statusListeners.add(l);
  return () => statusListeners.delete(l);
}

/** Subscribe to one event type ("*" for all). Returns an unsubscribe function. */
export function onWs(type: string, h: Handler): () => void {
  let set = handlers.get(type);
  if (!set) handlers.set(type, (set = new Set()));
  set.add(h);
  return () => set!.delete(h);
}

/** Deliver a message to subscribers as if it came from the server (used by the capture mock). */
export function emitLocal(msg: WsMessage): void {
  handlers.get(msg.type)?.forEach((h) => h(msg));
  handlers.get("*")?.forEach((h) => h(msg));
}

function url(): string {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}/ws`;
}

function connect() {
  clearTimeout(retryTimer);
  const token = getToken();
  if (!token) {
    setStatus("closed");
    return;
  }
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return;
  setStatus("connecting");
  let ws: WebSocket;
  try {
    ws = new WebSocket(url());
  } catch {
    schedule();
    return;
  }
  socket = ws;
  ws.onopen = () => ws.send(JSON.stringify({ type: "auth", token }));
  ws.onmessage = (ev) => {
    let msg: WsMessage;
    try {
      msg = JSON.parse(ev.data as string);
    } catch {
      return;
    }
    if (msg.type === "hello") {
      attempt = 0;
      setStatus("open");
      clearInterval(pingTimer);
      pingTimer = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "ping" }));
      }, 25000);
      if (topics.size) ws.send(JSON.stringify({ type: "subscribe", topics: [...topics.keys()] }));
      clearInterval(beatTimer);
      beat();
      beatTimer = setInterval(beat, HEARTBEAT_MS);
      // Anything may have changed while we were away: tell screens to refetch.
      emitLocal({ type: everOpened ? "reconnected" : "connected" });
      everOpened = true;
      return;
    }
    emitLocal(msg);
  };
  ws.onclose = (ev) => {
    clearInterval(pingTimer);
    clearInterval(beatTimer);
    if (socket === ws) socket = null;
    setStatus("closed");
    if (ev.code === 4401) {
      // Token rejected (revoked). The next HTTP call will 401 and clear it.
      attempt = Math.max(attempt, 4);
    }
    schedule();
  };
  ws.onerror = () => {
    /* onclose follows */
  };
}

function schedule() {
  clearTimeout(retryTimer);
  if (!started) return;
  const base = Math.min(30000, 1000 * 2 ** attempt);
  attempt = Math.min(attempt + 1, 6);
  retryTimer = setTimeout(connect, base / 2 + Math.random() * (base / 2));
}

function wake() {
  if (!started) return;
  if (document.visibilityState === "visible" && status !== "open") {
    attempt = 0;
    socket?.close();
    socket = null;
    connect();
  }
}

/** Send a message if the socket is authenticated and open. Returns whether it was sent. */
export function sendWs(msg: Record<string, unknown>): boolean {
  if (!socket || socket.readyState !== WebSocket.OPEN || status !== "open") return false;
  socket.send(JSON.stringify(msg));
  return true;
}

/** Ask the server for a topic's events while the returned function has not been called. */
export function subscribeTopic(topic: string): () => void {
  const n = topics.get(topic) ?? 0;
  topics.set(topic, n + 1);
  if (n === 0) sendWs({ type: "subscribe", topics: [topic] });
  let done = false;
  return () => {
    if (done) return;
    done = true;
    const left = (topics.get(topic) ?? 1) - 1;
    if (left > 0) topics.set(topic, left);
    else {
      topics.delete(topic);
      sendWs({ type: "unsubscribe", topics: [topic] });
    }
  };
}

export function startWs(): void {
  if (started) {
    connect();
    return;
  }
  started = true;
  document.addEventListener("visibilitychange", wake);
  window.addEventListener("online", wake);
  window.addEventListener("pageshow", wake);
  connect();
}

export function stopWs(): void {
  started = false;
  clearTimeout(retryTimer);
  clearInterval(pingTimer);
  clearInterval(beatTimer);
  socket?.close(1000);
  socket = null;
  setStatus("closed");
}
