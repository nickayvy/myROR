import type { ReactNode } from "react";
import { Icon } from "../components/ui";
import { navigate } from "../lib/router";

// Everything closet-related lives behind this one tab while the app focuses on the coach
// and task hand-off (2026-11-29). The screens themselves are unchanged.
const ROWS: [ReactNode, string, string][] = [
  [Icon.outfits, "Today's outfits", "/outfits"],
  [Icon.clothes, "My clothes", "/closet"],
  [Icon.add, "Add clothes", "/add"],
  [Icon.inbox, "Review new items", "/inbox"],
  [Icon.checkin, "Check in what I'm wearing", "/checkin"],
  [Icon.camera, "Mirror photo", "/capture"],
  [Icon.style, "Style profile", "/style"],
];

/** Paths that belong to the Closet tab (for highlighting it). */
export const WARDROBE_PATHS = ["/wardrobe", "/outfits", "/closet", "/add", "/inbox", "/checkin", "/capture", "/style"];

export function Wardrobe({ inboxCount = 0 }: { inboxCount?: number }) {
  return (
    <div className="page">
      <h1 className="large-title">Closet</h1>
      <p className="muted" style={{ marginTop: 0 }}>
        Outfits and the smart closet. On hold for now while the mirror focuses on coaching.
      </p>
      <div className="list mt">
        {ROWS.map(([icon, text, to]) => (
          <button key={to} className="list-row chev" onClick={() => navigate(to)}>
            <span className="row-icon" aria-hidden>
              {icon}
            </span>
            <span className="grow">{text}</span>
            {to === "/inbox" && inboxCount > 0 && <span className="chip">{inboxCount}</span>}
          </button>
        ))}
      </div>
    </div>
  );
}
