import { navigate } from "../lib/router";

export function More({ taskCount = 0 }: { taskCount?: number }) {
  const rows: [string, string, string][] = [
    ["✉️", "Tasks the mirror is handling", "/tasks"],
    ["📷", "Mirror photo", "/capture"],
    ["🧍", "Check in what I'm wearing", "/checkin"],
    ["✨", "Style profile", "/style"],
    ["⚙️", "Settings", "/settings"],
  ];
  return (
    <div className="page">
      <h1 className="large-title">More</h1>
      <div className="list mt">
        {rows.map(([icon, text, to]) => (
          <button key={to} className="list-row chev" onClick={() => navigate(to)}>
            <span aria-hidden style={{ width: 28, textAlign: "center" }}>
              {icon}
            </span>
            <span className="grow">{text}</span>
            {to === "/tasks" && taskCount > 0 && <span className="chip warn">{taskCount} to approve</span>}
          </button>
        ))}
      </div>
    </div>
  );
}
