import { useEffect, useState, useSyncExternalStore } from "react";
import { api, getToken, onTokenChange } from "./api/client";
import { startWs, stopWs } from "./api/ws";
import type { Inbox } from "./api/types";
import { Icon, Toaster } from "./components/ui";
import { useLoad, useOnline, useWsStatus } from "./lib/hooks";
import { match, navigate, usePath } from "./lib/router";
import { init as initUploads, resume as resumeUploads } from "./upload/queue";
import { Pair } from "./screens/Pair";
import { Today } from "./screens/Today";
import { Capture } from "./screens/Capture";
import { AddItems } from "./screens/AddItems";
import { InboxScreen } from "./screens/Inbox";
import { Closet } from "./screens/Closet";
import { ItemDetail } from "./screens/ItemDetail";
import { CheckinScreen } from "./screens/Checkin";
import { Style } from "./screens/Style";
import { Settings } from "./screens/Settings";
import { Outfits } from "./screens/Outfits";
import { WARDROBE_PATHS, Wardrobe } from "./screens/Wardrobe";
import { Tasks, pendingCount, useTasks } from "./screens/Tasks";
import { NowPlayingScreen } from "./screens/NowPlaying";
import { NetworkScreen } from "./screens/Network";

function useToken() {
  return useSyncExternalStore(onTokenChange, getToken);
}

// The app is coach-first (2026-11-29): the closet features sit behind one tab for now.
const TABS = [
  { path: "/", label: "Today", icon: Icon.today, match: (p: string) => p === "/" || p.startsWith("/nowplaying") },
  { path: "/tasks", label: "Tasks", icon: Icon.tasks, match: (p: string) => p.startsWith("/tasks") },
  { path: "/wardrobe", label: "Closet", icon: Icon.closet, match: (p: string) => WARDROBE_PATHS.some((x) => p === x || p.startsWith(x + "/")) },
  { path: "/settings", label: "Settings", icon: Icon.settings, match: (p: string) => p.startsWith("/settings") || p.startsWith("/network") || p === "/more" },
];

function TabBar({ path, inboxCount, taskCount }: { path: string; inboxCount: number; taskCount: number }) {
  return (
    <nav className="tabbar" aria-label="Main">
      {TABS.map((t) => {
        const on = t.match(path);
        return (
          <button key={t.path} className={`tab ${on ? "on" : ""}`} aria-current={on ? "page" : undefined} onClick={() => navigate(t.path)}>
            {t.icon}
            <span>{t.label}</span>
            {t.path === "/wardrobe" && inboxCount > 0 && <span className="badge">{inboxCount > 99 ? "99+" : inboxCount}</span>}
            {t.path === "/tasks" && taskCount > 0 && <span className="badge">{taskCount}</span>}
          </button>
        );
      })}
    </nav>
  );
}

function ConnectionPill() {
  const online = useOnline();
  const ws = useWsStatus();
  const [show, setShow] = useState(false);
  // Only complain after a few seconds closed, so brief reconnects don't flash.
  useEffect(() => {
    if (online && ws !== "closed") {
      setShow(false);
      return;
    }
    const t = setTimeout(() => setShow(true), online ? 4000 : 500);
    return () => clearTimeout(t);
  }, [online, ws]);
  if (!show) return null;
  return <div className="offline-pill">{online ? "Reconnecting to the mirror…" : "No connection"}</div>;
}

export function App() {
  const token = useToken();
  const path = usePath();
  const paired = !!token;

  useEffect(() => {
    if (!paired) {
      stopWs();
      if (!path.startsWith("/pair")) navigate("/pair", { replace: true });
      return;
    }
    startWs();
    void initUploads().then(resumeUploads);
  }, [paired, path]);

  const inbox = useLoad(() => (paired ? api<Inbox>("/api/inbox?limit=500") : Promise.resolve({ count: 0, entries: [] })), [paired], ["inbox.updated", "inbox.changed"]);
  const inboxCount = inbox.data?.count ?? 0;
  const tasks = useTasks();
  const taskCount = paired ? pendingCount(tasks.data) : 0;

  if (!paired || path.startsWith("/pair")) {
    return (
      <div className="app no-tabs">
        <Pair />
        <Toaster />
      </div>
    );
  }

  let screen: React.ReactNode;
  let m: Record<string, string> | null;
  if (path === "/") screen = <Today taskCount={taskCount} />;
  else if (path === "/capture") screen = <Capture />;
  else if (path === "/add") screen = <AddItems />;
  else if (path === "/inbox") screen = <InboxScreen onChanged={inbox.reload} />;
  else if (path === "/closet") screen = <Closet />;
  else if ((m = match("/closet/:id", path))) screen = <ItemDetail id={m.id} />;
  else if ((m = match("/checkin/:id", path))) screen = <CheckinScreen photoId={m.id} />;
  else if (path === "/checkin") screen = <CheckinScreen />;
  else if (path === "/style") screen = <Style />;
  else if (path === "/settings") screen = <Settings />;
  else if (path === "/tasks") screen = <Tasks />;
  else if (path === "/wardrobe") screen = <Wardrobe inboxCount={inboxCount} />;
  else if (path === "/outfits") screen = <Outfits />;
  else if (path === "/nowplaying") screen = <NowPlayingScreen />;
  else if (path === "/network") screen = <NetworkScreen />;
  else if (path === "/more") screen = <Settings />;
  else screen = <Today taskCount={taskCount} />;

  return (
    <div className="app">
      <ConnectionPill />
      {screen}
      <TabBar path={path} inboxCount={inboxCount} taskCount={taskCount} />
      <Toaster />
    </div>
  );
}
