import { ApiError, api } from "../api/client";
import type { CoachState, TodayPayload, WeatherSnapshot } from "../api/types";
import { Banner, LoadError, label, timeOf } from "../components/ui";
import { useLoad, useWsEvent } from "../lib/hooks";
import { navigate } from "../lib/router";
import { MiniPlayer } from "./NowPlaying";

const CONDITION: Record<string, [string, string]> = {
  clear: ["☀️", "Clear"],
  partly_cloudy: ["⛅️", "Partly cloudy"],
  cloudy: ["☁️", "Cloudy"],
  fog: ["🌫️", "Fog"],
  drizzle: ["🌦️", "Drizzle"],
  rain: ["🌧️", "Rain"],
  snow: ["🌨️", "Snow"],
  sleet: ["🌨️", "Sleet"],
  thunderstorm: ["⛈️", "Thunderstorms"],
  unknown: ["🌡️", ""],
};

function temp(w: WeatherSnapshot, c: number | null | undefined): string {
  if (c === null || c === undefined) return "–";
  return `${Math.round(w.display_unit === "F" ? (c * 9) / 5 + 32 : c)}°`;
}

function Weather({ w }: { w: WeatherSnapshot | null | undefined }) {
  if (!w)
    return (
      <div className="card pad">
        <div className="small">No weather yet. It appears once the mirror knows where it is.</div>
        <div className="tiny mt">
          Set <span className="mono">WEATHER_LAT</span> and <span className="mono">WEATHER_LON</span> in the mirror's <span className="mono">.env</span>.
        </div>
      </div>
    );
  const [icon, cond] = CONDITION[w.condition || "unknown"] ?? CONDITION.unknown;
  return (
    <div className="card weather">
      <div style={{ fontSize: 44 }} aria-hidden>
        {icon}
      </div>
      <div className="temp">{temp(w, w.temp_c)}</div>
      <div className="grow small">
        <div style={{ fontWeight: 600 }}>{w.summary || cond}</div>
        <div className="muted">
          H {temp(w, w.high_c)} · L {temp(w, w.low_c)}
          {w.precip_probability != null && ` · ${Math.round(w.precip_probability * 100)}% rain`}
        </div>
      </div>
    </div>
  );
}

export function Today({ taskCount = 0 }: { taskCount?: number }) {
  const today = useLoad(() => api<TodayPayload>("/api/today"), [], ["today.updated"]);
  // The coach's own to-do list. 503 means the coach is off (COACH_LLM=off): hide the section.
  const coach = useLoad(
    () => api<CoachState>("/api/coach/state").catch((e) => (e instanceof ApiError && e.status === 503 ? null : Promise.reject(e))),
    [],
    ["coach.add_todo", "coach.complete_todo", "coach.say"],
  );
  useWsEvent("today.updated", (m) => {
    if (m.data && typeof m.data === "object") today.setData(() => m.data as TodayPayload);
  });
  const t = today.data;
  const dateLabel = new Date().toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" });
  const open = (t?.reminders ?? []).filter((r) => !r.completed);

  return (
    <div className="page">
      <h1 className="large-title">Today</h1>
      <p className="today-date">{dateLabel}</p>

      <MiniPlayer />

      {today.error && !t ? (
        <LoadError
          error={today.error}
          retry={() => void today.reload()}
        />
      ) : null}
      {t?.spend_mode === "blocked" && (
        <Banner kind="bad">
          <b>Monthly AI budget reached.</b> The coach and task helper pause until next month or until the cap is raised.
        </Banner>
      )}
      {t?.spend_mode === "degraded" && (
        <Banner kind="warn">
          <b>AI budget nearly used.</b> The mirror is saving the rest for essentials this month.
        </Banner>
      )}
      {t?.stale && t.stale.length > 0 && (
        <Banner kind="warn">
          Out of date: {t.stale.map((s) => label(s)).join(", ")}. The mirror will refresh when it can.
        </Banner>
      )}
      {taskCount > 0 && (
        <Banner kind="info" action={<button className="btn small primary" onClick={() => navigate("/tasks")}>Review</button>}>
          {taskCount === 1 ? "An email draft is waiting for your OK." : `${taskCount} email drafts are waiting for your OK.`}
        </Banner>
      )}

      {today.error && !t ? null : (
        <>
      {!t && !today.error ? (
        <div className="skeleton" style={{ height: 92 }} />
      ) : t ? (
        <Weather w={t.weather} />
      ) : null}

      {coach.data && (
        <>
          <div className="section-title">Coach's to-dos</div>
          <div className="list">
            {coach.data.todos.filter((x) => !x.done).length === 0 ? (
              <div className="event muted small">Nothing yet. Tell the mirror what today needs, and it'll keep the list here.</div>
            ) : (
              coach.data.todos
                .filter((x) => !x.done)
                .sort((a, b) => Number(b.priority === "high") - Number(a.priority === "high"))
                .map((x) => (
                  <div className={`todo ${x.priority === "high" ? "high" : ""}`} key={x.title}>
                    <span className="dot" aria-hidden />
                    <span className="grow">{x.title}</span>
                    {x.priority === "high" && <span className="prio">Top priority</span>}
                  </div>
                ))
            )}
          </div>
        </>
      )}

      <div className="section-title">Calendar</div>
      <div className="list">
        {!t ? (
          <div className="event muted small">…</div>
        ) : (t.events ?? []).length === 0 ? (
          <div className="event muted small">Nothing on the calendar today.</div>
        ) : (
          (t.events ?? []).map((e) => (
            <div className="event" key={e.uid}>
              <div className="time">{e.all_day ? "All day" : timeOf(e.start)}</div>
              <div className="grow">
                <div style={{ fontWeight: 500 }}>{e.title}</div>
                {e.location && <div className="tiny">{e.location}</div>}
              </div>
            </div>
          ))
        )}
      </div>

      <div className="section-title">Reminders</div>
      <div className="list">
        {!t ? (
          <div className="event muted small">…</div>
        ) : open.length === 0 ? (
          <div className="event muted small">
            {t.last_sync?.reminders ? "All done." : "No reminders synced yet. Set up the Reminders Shortcut in Settings."}
          </div>
        ) : (
          open.map((r) => (
            <div className="event" key={r.id}>
              <div className="time">{r.due ? timeOf(r.due) : ""}</div>
              <div className="grow">
                <div>{r.title}</div>
                {r.list && <div className="tiny">{r.list}</div>}
              </div>
            </div>
          ))
        )}
      </div>
        </>
      )}
      {today.error && t ? <p className="tiny center mt">Showing the last update. {today.error instanceof ApiError ? "" : "The mirror is unreachable."}</p> : null}
    </div>
  );
}
