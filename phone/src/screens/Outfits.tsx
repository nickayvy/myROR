import { useRef, useState } from "react";
import { api, errorMessage, post } from "../api/client";
import type { Checkin, OutfitView, OutfitsPayload, PhotoStatus, TodayPayload } from "../api/types";
import { Banner, Empty, Img, LoadError, Nav, Spinner, label } from "../components/ui";
import { toast, useLoad, useWsEvent } from "../lib/hooks";
import { navigate } from "../lib/router";

// Moved from Today when the app pivoted to the coach (2026-11-29). Unchanged otherwise.

function OutfitCard({ o, busy, onFeedback, onWorn, voted }: { o: OutfitView; busy: boolean; voted?: 1 | -1; onFeedback: (v: 1 | -1) => void; onWorn: () => void }) {
  const items = o.items.slice(0, 4);
  return (
    <div className="card outfit">
      {o.collage_url ? (
        <Img className="collage" src={o.collage_url} alt="Outfit collage" />
      ) : (
        <div className={`outfit-items n${items.length}`}>
          {items.map((i) => (
            <Img key={i.item_id} src={i.cutout_url} alt={i.name || i.slot} fallback={label(i.name || i.slot)} />
          ))}
        </div>
      )}
      <div style={{ padding: 14 }}>
        <div style={{ fontSize: 16, lineHeight: 1.4 }}>{o.reasoning}</div>
        <div className="chips mt">
          {o.items.map((i) => (
            <button key={i.item_id} className="chip" onClick={() => navigate(`/closet/${i.item_id}`)}>
              {label(i.name || i.subcategory || i.slot)}
              {i.state === "dirty" && " · dirty"}
            </button>
          ))}
        </div>
        <div className="thumbs mt">
          <button className={`btn ${voted === 1 ? "selected" : ""}`} aria-label="I like this" aria-pressed={voted === 1} disabled={busy} onClick={() => onFeedback(1)}>
            👍
          </button>
          <button className={`btn ${voted === -1 ? "selected" : ""}`} aria-label="Not for me" aria-pressed={voted === -1} disabled={busy} onClick={() => onFeedback(-1)}>
            👎
          </button>
          <button className="btn tinted" style={{ flex: 2 }} disabled={busy} onClick={onWorn}>
            Wearing this
          </button>
        </div>
        {o.source === "rules" && <div className="tiny mt">Picked by rules (no AI suggestion today).</div>}
      </div>
    </div>
  );
}

export function Outfits() {
  const today = useLoad(() => api<TodayPayload>("/api/today"), [], ["today.updated"]);
  const outfits = useLoad(() => api<OutfitsPayload>("/api/outfits"), [], ["today.updated", "outfits.updated"]);
  // The newest check-in photo that still has unanswered garments, if any.
  const checkins = useLoad(
    async () => {
      const lists = await Promise.all(
        ["mirror_checkin", "phone_fullbody"].map((s) => api<{ photos: PhotoStatus[] }>(`/api/photos?source=${s}&limit=3`).then((r) => r.photos)),
      );
      const latest = lists.flat().filter((p) => p.status === "done").sort((a, b) => b.uploaded_at.localeCompare(a.uploaded_at))[0];
      if (!latest || Date.now() - new Date(latest.uploaded_at).getTime() > 36 * 3600_000) return [];
      const c = await api<Checkin>(`/api/checkins/${latest.photo_id}`);
      return c.garments.some((g) => g.status === "pending") ? [latest] : [];
    },
    [],
    ["checkin.ready", "wear.logged"],
  );
  const [busy, setBusy] = useState(false);
  const [voted, setVoted] = useState<Record<string, 1 | -1>>({});
  const [index, setIndex] = useState(0);
  const scroller = useRef<HTMLDivElement>(null);

  useWsEvent("checkin.ready", (m) => {
    const id = (m.data as { photo_id?: string })?.photo_id;
    if (id) toast({ text: "Your mirror photo is ready.", action: { label: "Check in", run: () => navigate(`/checkin/${id}`) } });
  });

  async function reroll() {
    setBusy(true);
    try {
      const res = await post<OutfitsPayload>("/api/outfits/reroll", {});
      outfits.setData(() => res);
      setVoted({});
      setIndex(0);
      scroller.current?.scrollTo({ left: 0, behavior: "smooth" });
      if (!res.outfits.length) toast(res.message || "No other outfits right now.");
    } catch (e) {
      toast({ text: errorMessage(e), kind: "error" });
    } finally {
      setBusy(false);
    }
  }
  async function feedback(o: OutfitView, v: 1 | -1) {
    setVoted((x) => ({ ...x, [o.id]: v }));
    try {
      await post(`/api/outfits/${o.id}/feedback`, { value: v });
      toast(v === 1 ? "Noted: more like this." : "Noted: less like this.");
    } catch (e) {
      setVoted((x) => {
        const c = { ...x };
        delete c[o.id];
        return c;
      });
      toast({ text: errorMessage(e), kind: "error" });
    }
  }
  async function worn(o: OutfitView) {
    setBusy(true);
    try {
      const r = await post<{ logged: string[] }>(`/api/outfits/${o.id}/worn`, {});
      toast(r.logged.length ? "Logged as worn today." : "Already logged for today.");
    } catch (e) {
      toast({ text: errorMessage(e), kind: "error" });
    } finally {
      setBusy(false);
    }
  }

  const t = today.data;
  const pendingCheckin = (checkins.data ?? [])[0];

  return (
    <div className="page">
      <Nav title="Outfits" backTo="/wardrobe" right={<button className="btn plain" onClick={() => navigate("/capture")}>📷</button>} />
      {t?.spend_mode === "blocked" && (
        <Banner kind="bad">
          <b>Monthly AI budget reached.</b> Outfits come from simple rules until next month or until the cap is raised.
        </Banner>
      )}
      {pendingCheckin && (
        <Banner kind="info" action={<button className="btn small primary" onClick={() => navigate(`/checkin/${pendingCheckin.photo_id}`)}>Review</button>}>
          Did you wear these? Confirm your latest mirror photo.
        </Banner>
      )}
      <div className="row-between">
        <div className="section-title">Outfits</div>
        <button className="btn plain small" disabled={busy || !outfits.data} onClick={() => void reroll()} style={{ marginTop: 16 }}>
          {busy ? <Spinner small /> : "↻ Something else"}
        </button>
      </div>
      {outfits.error && !outfits.data ? (
        <div className="card pad">
          <LoadError error={outfits.error} retry={outfits.reload} />
        </div>
      ) : !outfits.data ? (
        <div className="skeleton" style={{ aspectRatio: "4 / 5", width: "calc(100% - 28px)" }} />
      ) : outfits.data.outfits.length === 0 ? (
        <div className="card">
          <Empty
            icon="👕"
            title="No outfits yet"
            action={
              <div className="btn-row" style={{ maxWidth: 320, margin: "0 auto" }}>
                <button className="btn primary" onClick={() => navigate("/add")}>
                  Add clothes
                </button>
                <button className="btn" disabled={busy} onClick={() => void reroll()}>
                  Try again
                </button>
              </div>
            }
          >
            {outfits.data.message || "Add a few tops, bottoms and shoes, confirm them in the inbox, and the mirror will start suggesting outfits."}
            {outfits.data.notes?.length ? <span className="tiny" style={{ display: "block", marginTop: 8 }}>{outfits.data.notes.join(" ")}</span> : null}
          </Empty>
        </div>
      ) : (
        <>
          <div
            className="outfit-scroller"
            ref={scroller}
            onScroll={(e) => {
              const el = e.currentTarget;
              const w = el.firstElementChild ? (el.firstElementChild as HTMLElement).offsetWidth + 12 : el.clientWidth;
              setIndex(Math.round(el.scrollLeft / w));
            }}
          >
            {outfits.data.outfits.map((o) => (
              <OutfitCard key={o.id} o={o} busy={busy} voted={voted[o.id]} onFeedback={(v) => void feedback(o, v)} onWorn={() => void worn(o)} />
            ))}
          </div>
          {outfits.data.outfits.length > 1 && (
            <div className="dots" aria-hidden>
              {outfits.data.outfits.map((o, i) => (
                <span key={o.id} className={i === index ? "on" : ""} />
              ))}
            </div>
          )}
        </>
      )}

    </div>
  );
}
