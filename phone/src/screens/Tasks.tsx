import { useState } from "react";
import { api, errorMessage } from "../api/client";
import type { DelegatedTask } from "../api/types";
import { Empty, LoadError, Loading, Nav, Sheet, Spinner, relTime } from "../components/ui";
import { toast, useLoad } from "../lib/hooks";

const GMAIL_DRAFTS = "https://mail.google.com/mail/u/0/#drafts";

const STATUS_TEXT: Record<DelegatedTask["status"], string> = {
  queued: "Waiting",
  running: "Working on it",
  needs_approval: "Needs your OK",
  needs_you: "Needs you",
  failed: "Didn't work",
  sent: "Sent",
  discarded: "Discarded",
};

export function useTasks() {
  return useLoad(() => api<DelegatedTask[]>("/api/delegate"), [], ["delegate.updated"]);
}

/** Drafts waiting for approval: the More tab badge and the Today banner use this. */
export function pendingCount(tasks: DelegatedTask[] | undefined): number {
  return (tasks ?? []).filter((t) => t.status === "needs_approval").length;
}

function DraftCard({ t, onDone }: { t: DelegatedTask; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState<"" | "send" | "discard">("");
  const d = t.draft!;

  async function act(kind: "send" | "discard") {
    setBusy(kind);
    try {
      await api(`/api/delegate/${t.id}/${kind}`, { method: "POST" });
      toast({ text: kind === "send" ? `Sent to ${d.to}.` : "Draft discarded.", kind: "ok" });
      onDone();
    } catch (e) {
      toast({ text: errorMessage(e), kind: "error" });
    } finally {
      setBusy("");
      setConfirm(false);
    }
  }

  return (
    <div className="card pad" style={{ marginBottom: 12 }}>
      <div className="row-between">
        <span className="chip warn">Needs your OK</span>
        <span className="muted" style={{ fontSize: 13 }}>
          {relTime(t.updated_at)}
        </span>
      </div>
      <p style={{ margin: "10px 0 12px" }}>{t.summary || t.task}</p>
      <div className="draft-meta">
        <span>To</span>
        <b>{d.to}</b>
        <span>Subject</span>
        <b>{d.subject}</b>
      </div>
      <div className={`draft-body ${open ? "" : "clamp"}`} onClick={() => setOpen(true)}>
        {d.body}
      </div>
      {!open && d.body.split("\n").length + d.body.length / 60 > 5 && (
        <button className="btn plain" style={{ paddingLeft: 0 }} onClick={() => setOpen(true)}>
          Show all
        </button>
      )}
      <div className="btn-row mt">
        <button className="btn primary" disabled={!!busy} onClick={() => setConfirm(true)}>
          {busy === "send" ? <Spinner small /> : "Send"}
        </button>
        <a className="btn tinted" href={GMAIL_DRAFTS} target="_blank" rel="noreferrer">
          Edit in Gmail
        </a>
      </div>
      <button className="btn danger block mt" disabled={!!busy} onClick={() => act("discard")}>
        {busy === "discard" ? <Spinner small /> : "Discard draft"}
      </button>

      {confirm && (
        <Sheet title="Send this email?" onClose={() => setConfirm(false)}>
          <p style={{ marginTop: 0 }}>
            It goes to <b>{d.to}</b> from your Gmail. This can't be undone.
          </p>
          <p className="muted" style={{ fontSize: 14 }}>
            If you edited the draft in Gmail, your edited version is what gets sent.
          </p>
          <button className="btn primary big block mt" disabled={!!busy} onClick={() => act("send")}>
            {busy === "send" ? <Spinner small /> : `Send to ${d.to}`}
          </button>
        </Sheet>
      )}
    </div>
  );
}

function Row({ t }: { t: DelegatedTask }) {
  const kind =
    t.status === "sent" ? "ok" : t.status === "failed" || t.status === "needs_you" ? "bad" : "";
  return (
    <div className="task-row">
      <div className="grow">
        <div className="ellipsis" style={{ fontWeight: 500 }}>
          {t.task}
        </div>
        <div className="muted" style={{ fontSize: 14, marginTop: 2 }}>
          {t.summary || "On it."}
        </div>
      </div>
      <div style={{ textAlign: "right", flexShrink: 0 }}>
        <span className={`chip ${kind}`}>
          {(t.status === "queued" || t.status === "running") && <Spinner small />} {STATUS_TEXT[t.status]}
        </span>
        <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
          {relTime(t.updated_at)}
        </div>
      </div>
    </div>
  );
}

function NewTask({ onAdded }: { onAdded: () => void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const task = text.trim();
    if (task.length < 3) return;
    setBusy(true);
    try {
      await api("/api/delegate", { method: "POST", body: { task, kind: "email_draft" } });
      setText("");
      toast("On it. The draft will show up here.");
      onAdded();
    } catch (err) {
      toast({ text: errorMessage(err), kind: "error" });
    } finally {
      setBusy(false);
    }
  }
  return (
    <form onSubmit={submit} className="row" style={{ marginBottom: 8 }}>
      <input
        className="input"
        placeholder="Email Sarah about the invoice"
        aria-label="Hand off an email"
        maxLength={200}
        value={text}
        onChange={(e) => setText(e.target.value)}
        style={{ flex: 1 }}
      />
      <button className="btn primary" disabled={busy || text.trim().length < 3}>
        {busy ? <Spinner small /> : "Hand off"}
      </button>
    </form>
  );
}

export function Tasks() {
  const tasks = useTasks();
  if (tasks.error && !tasks.data) return <LoadError error={tasks.error} retry={tasks.reload} />;
  const all = tasks.data ?? [];
  const waiting = all.filter((t) => t.status === "needs_approval" && t.draft);
  const active = all.filter((t) => t.status === "queued" || t.status === "running");
  const attention = all.filter((t) => t.status === "needs_you" || t.status === "failed");
  const done = all.filter((t) => t.status === "sent" || t.status === "discarded");

  return (
    <div className="page">
      <Nav title="Tasks" backTo="/more" />
      <p className="muted" style={{ marginTop: 0 }}>
        Emails the mirror drafts for you wait here. Nothing is sent until you tap Send.
      </p>
      <NewTask onAdded={tasks.reload} />

      {tasks.loading && !tasks.data ? (
        <Loading />
      ) : all.length === 0 ? (
        <Empty icon="✉️" title="Nothing handed off yet">
          Tell the mirror something like "email Sarah about the invoice", or type it above.
        </Empty>
      ) : (
        <>
          {waiting.length > 0 && <div className="section-title">Needs your OK</div>}
          {waiting.map((t) => (
            <DraftCard key={t.id} t={t} onDone={tasks.reload} />
          ))}
          {[
            ["Working on it", active],
            ["Needs you", attention],
            ["Done", done.slice(0, 15)],
          ].map(([title, list]) =>
            (list as DelegatedTask[]).length ? (
              <div key={title as string}>
                <div className="section-title">{title as string}</div>
                <div className="card">
                  {(list as DelegatedTask[]).map((t) => (
                    <Row key={t.id} t={t} />
                  ))}
                </div>
              </div>
            ) : null,
          )}
        </>
      )}
    </div>
  );
}
