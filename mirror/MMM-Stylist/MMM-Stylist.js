/* global Module, Log, MM */
/* MMM-Stylist: today's outfit, reminders, the camera capture flow and pairing on the mirror.
 *
 * Two-way glass: black pixels read as mirror, so everything is light on pure black; the
 * only large bright areas are the outfit card (images need a light background), the
 * pairing QR card, and the deliberate full-white capture flash.
 *
 * States: off (nobody present for `offDelay`), ambient (no outfit to show), outfit,
 * capture (full-screen overlay), plus status bits (offline, stale data, pairing QR).
 * If the backend is down the module shows its last data with a small "offline" note
 * and MagicMirror's own clock/weather/calendar modules carry on unaffected.
 */
Module.register("MMM-Stylist", {
	defaults: {
		apiHost: "127.0.0.1",
		apiPort: 8000,
		offDelay: 3 * 60 * 1000, // blank this long after the presence sensor goes quiet (0 = never)
		blankOtherModules: true, // "off" hides every module, not just this one
		cycleInterval: 25 * 1000, // time on each outfit before showing the next alternative
		maxOutfits: 3,
		showReminders: true,
		maxReminders: 5,
		showReason: true,
		phoneBaseUrl: null, // e.g. "http://192.168.1.20:8000" (what the pairing QR opens)
		browserApiBase: null, // where the *browser* reaches the API for images; default http://apiHost:apiPort
		pairWhenUnpaired: true, // show the pairing QR by itself until a phone is paired
		staleAfterHours: 3, // flag reminders as stale when the last push is older than this
		showNowPlaying: true, // the "Now Playing" card when the phone streams to the mirror
		showStreamStats: true // bitrate sparkline, RTT, jitter and loss under the card
	},

	getStyles () {
		return ["MMM-Stylist.css"];
	},

	start () {
		this.today = null;
		this.outfits = [];
		this.status = null;
		this.online = null;
		this.capture = { state: "idle" };
		this.coverOpen = false;
		this.present = true; // assume someone is there until the sensor says otherwise
		this.idx = 0;
		this.pair = null;
		this.offTimer = null;
		this.cycleTimer = null;
		this.isOff = false;
		this.root = null;
		this.overlay = null;
		this.banner = null;
		this.np = null; // NowPlaying snapshot
		this.npStats = null;
		this.npOffset = 0; // server clock minus ours (node_helper measures it)
		this.npKey = "";
		this.npTimer = null;
		this.sendSocketNotification("INIT", {
			apiHost: this.config.apiHost,
			apiPort: this.config.apiPort,
			phoneBaseUrl: this.config.phoneBaseUrl,
			browserApiBase: this.config.browserApiBase,
			pairWhenUnpaired: this.config.pairWhenUnpaired,
			nowPlaying: this.config.showNowPlaying
		});
		setInterval(() => this.renderStatus(), 60 * 1000); // keeps "x min ago" honest; no network
	},

	notificationReceived (n) {
		if (n === "DOM_OBJECTS_CREATED") {
			this.ensureBodyLayers();
			this.render();
		} else if (n === "STYLIST_SHOW_PAIRING") {
			this.sendSocketNotification("PAIR_REQUEST", { forced: true });
		} else if (n === "STYLIST_HIDE_PAIRING") {
			this.pair = null;
			this.renderPair();
		} else if (n === "USER_PRESENCE") {
			// Compatible with presence modules such as MMM-PIR-Sensor.
		}
	},

	socketNotificationReceived (n, p) {
		switch (n) {
			case "ONLINE":
				this.online = p.online;
				this.renderStatus();
				break;
			case "TODAY":
				this.today = p;
				this.renderReminders();
				this.renderStatus();
				break;
			case "OUTFITS":
				this.outfits = (p && p.outfits ? p.outfits : []).slice(0, this.config.maxOutfits);
				if (this.idx >= this.outfits.length) this.idx = 0;
				this.renderOutfit();
				break;
			case "STATUS":
				this.status = p;
				this.renderStatus();
				break;
			case "CAPTURE":
				this.capture = p || { state: "idle" };
				if (this.capture.state && this.capture.state !== "idle") this.setPresent(true);
				this.renderCapture();
				break;
			case "COVER":
				this.coverOpen = !!p.open;
				this.renderCapture();
				break;
			case "PRESENCE":
				this.setPresent(!!p.present);
				break;
			case "PAIR":
				this.pair = p;
				this.setPresent(true);
				this.renderPair();
				break;
			case "NP_STATE":
				if (!p || !p.state) break;
				// ignore older snapshots (a reconnect can deliver one after a newer event)
				// (a restarted server resets `version`, but its clock keeps moving)
				if (this.np && p.state.source === this.np.source && p.state.version < this.np.version && p.state.server_time_ms <= this.np.server_time_ms) break;
				this.np = p.state;
				this.npOffset = p.offset || 0;
				// Music at the mirror (AirPlay, the stream lab) wakes it; Spotify may be playing
				// in the car or at work, so it only shows while someone is here.
				if (this.np.active && this.np.playback.state === "playing" && this.np.source !== "spotify") this.setPresent(true);
				this.renderNowPlaying();
				break;
			case "NP_STATS":
				this.npStats = p;
				this.renderNowPlayingStats();
				break;
			case "PAIR_DONE":
				this.pair = null;
				this.renderPair();
				break;
			default:
				break;
		}
	},

	/* ---------- presence / off ---------- */

	setPresent (present) {
		this.present = present;
		clearTimeout(this.offTimer);
		if (present) {
			if (this.isOff) this.wake();
			return;
		}
		if (!this.config.offDelay) return;
		this.offTimer = setTimeout(() => this.sleep(), this.config.offDelay);
	},

	sleep () {
		if (this.busy()) return; // never blank mid-capture or while pairing
		this.isOff = true;
		this.stopCycle();
		const mods = this.config.blankOtherModules ? MM.getModules() : [this];
		mods.enumerate((m) => m.hide(1500, () => {}, { lockString: "stylist-off" }));
	},

	wake () {
		this.isOff = false;
		const mods = this.config.blankOtherModules ? MM.getModules() : [this];
		mods.enumerate((m) => m.show(600, () => {}, { lockString: "stylist-off" }));
		this.renderOutfit();
	},

	busy () {
		return (this.capture && this.capture.state && this.capture.state !== "idle") || !!this.pair;
	},

	/* ---------- DOM ---------- */

	getDom () {
		if (!this.root) {
			const root = document.createElement("div");
			root.className = "stylist";
			root.innerHTML = `
				<div class="stylist-np" hidden></div>
				<div class="stylist-pair" hidden></div>
				<div class="stylist-outfit" hidden></div>
				<div class="stylist-reminders" hidden></div>
				<div class="stylist-status"></div>`;
			this.root = root;
		}
		return this.root;
	},

	part (sel) {
		return this.root ? this.root.querySelector(sel) : null;
	},

	ensureBodyLayers () {
		if (!this.overlay) {
			this.overlay = document.createElement("div");
			this.overlay.className = "stylist-capture";
			this.overlay.hidden = true;
			document.body.appendChild(this.overlay);
		}
		if (!this.banner) {
			this.banner = document.createElement("div");
			this.banner.className = "stylist-cover-banner";
			this.banner.hidden = true;
			this.banner.textContent = "Camera uncovered · slide the cover closed";
			document.body.appendChild(this.banner);
		}
	},

	render () {
		this.renderOutfit();
		this.renderReminders();
		this.renderStatus();
		this.renderCapture();
		this.renderPair();
		this.renderNowPlaying();
	},

	esc (s) {
		return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c]));
	},

	/* ---------- now playing ---------- */

	fmtTime (ms) {
		if (ms == null || !isFinite(ms) || ms < 0) return "–:––";
		const s = Math.floor(ms / 1000);
		return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
	},

	npPosition () {
		const pb = this.np.playback;
		if (pb.state !== "playing") return pb.position_ms;
		return pb.position_ms + Math.max(0, Date.now() + this.npOffset - pb.anchor_ms) * (pb.rate || 1);
	},

	/* Built once per track (so the artwork never flickers); the progress bar and the
	   stats line are then updated in place. */
	renderNowPlaying () {
		const el = this.part(".stylist-np");
		if (!el) return;
		const np = this.np;
		if (!this.config.showNowPlaying || !np || !np.active) {
			el.hidden = true;
			el.innerHTML = "";
			this.npKey = "";
			clearInterval(this.npTimer);
			this.npTimer = null;
			return;
		}
		const t = np.track;
		const key = [t.title, t.artist, t.album, t.artwork_url].join("\u0000");
		if (key !== this.npKey) {
			this.npKey = key;
			const art = t.artwork_url
				? `<img class="np-art" alt="" src="${this.esc(t.artwork_url)}">`
				: "<div class=\"np-art np-art-none\">♪</div>";
			el.innerHTML = `
				<div class="np-card">
					${art}
					<div class="np-body">
						<div class="np-title">${this.esc(t.title || "Unknown title")}</div>
						<div class="np-artist">${this.esc([t.artist, t.album].filter(Boolean).join(" — "))}</div>
						<div class="np-bar"><span></span></div>
						<div class="np-times"><span class="np-pos"></span><span class="np-state"></span><span class="np-left"></span></div>
					</div>
				</div>
				<div class="np-stats" hidden></div>`;
			const im = el.querySelector("img.np-art");
			if (im) im.addEventListener("error", () => im.replaceWith(Object.assign(document.createElement("div"), { className: "np-art np-art-none", textContent: "♪" })), { once: true });
		}
		el.hidden = false;
		el.classList.toggle("paused", np.playback.state !== "playing");
		this.tickNowPlaying();
		this.renderNowPlayingStats();
		if (np.playback.state === "playing" && !this.npTimer) {
			this.npTimer = setInterval(() => this.tickNowPlaying(), 500);
		} else if (np.playback.state !== "playing") {
			clearInterval(this.npTimer);
			this.npTimer = null;
		}
	},

	tickNowPlaying () {
		const el = this.part(".stylist-np");
		if (!el || !this.np || el.hidden) return;
		const dur = this.np.track.duration_ms || 0;
		const pos = Math.min(this.npPosition(), dur || Infinity);
		const bar = el.querySelector(".np-bar span");
		if (bar) bar.style.width = dur > 0 ? `${Math.min(100, (pos / dur) * 100)}%` : "0%";
		const set = (sel, text) => { const n = el.querySelector(sel); if (n) n.textContent = text; };
		set(".np-pos", this.fmtTime(pos));
		set(".np-left", dur > 0 ? `-${this.fmtTime(dur - pos)}` : "");
		set(".np-state", this.np.playback.state === "playing" ? "" : "Paused");
	},

	sparkline (data, target) {
		if (!data || data.length < 2) return "";
		const w = 160, h = 28;
		const max = Math.max(1, target || 0, ...data) * 1.15;
		const pts = data.map((v, i) => `${((i / (data.length - 1)) * w).toFixed(1)},${(h - (v / max) * h).toFixed(1)}`).join(" ");
		const ty = target ? (h - (target / max) * h).toFixed(1) : null;
		return `<svg class="np-spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">${ty ? `<line x1="0" x2="${w}" y1="${ty}" y2="${ty}"/>` : ""}<polyline points="${pts}"/></svg>`;
	},

	renderNowPlayingStats () {
		const el = this.part(".stylist-np .np-stats");
		if (!el) return;
		const s = this.npStats;
		if (!this.config.showStreamStats || !s || !this.np || this.np.playback.state !== "playing") {
			el.hidden = true;
			return;
		}
		const n = (v, d = 0) => (v == null || !isFinite(v) ? "—" : Number(v).toFixed(d));
		const bad = (v, warn, worse) => (v == null ? "" : v >= worse ? "bad" : v >= warn ? "warn" : "");
		const who = this.np.peer && this.np.peer.name ? this.esc(this.np.peer.name) : "Phone";
		if (this.np.source === "spotify") {
			// nothing streams to the mirror: show the API round trip, not a stream
			el.innerHTML = `
			<div class="np-kv"><span>Spotify API RTT <b>${n(s.rtt_ms)}</b> ms</span></div>
			<div class="np-route">${who} · Spotify</div>`;
			el.hidden = false;
			return;
		}
		el.innerHTML = `
			<div class="np-rate"><b>${n(s.bitrate_kbps)}</b> kbps${s.target_kbps ? ` <span class="np-dim">/ ${n(s.target_kbps)}</span>` : ""}</div>
			${this.sparkline((s.history_kbps || []).slice(-40), s.target_kbps)}
			<div class="np-kv">
				<span>RTT <b>${n(s.rtt_ms, 1)}</b> ms</span>
				<span class="${bad(s.jitter_ms, 20, 50)}">jitter <b>${n(s.jitter_ms, 1)}</b> ms</span>
				${s.loss_pct != null ? `<span class="${bad(s.loss_pct, 1, 5)}">loss <b>${n(s.loss_pct, 1)}</b>%</span>` : ""}
				${s.retrans != null ? `<span>retx <b>${n(s.retrans)}</b></span>` : ""}
				${s.buffer_ms != null ? `<span class="${s.buffer_ms < 120 ? "bad" : ""}">buffer <b>${n(s.buffer_ms)}</b> ms</span>` : ""}
			</div>
			<div class="np-route">${who} → Mirror · ${this.esc(this.np.transport || "")}</div>`;
		el.hidden = false;
	},

	/* ---------- outfit ---------- */

	stopCycle () {
		clearInterval(this.cycleTimer);
		this.cycleTimer = null;
	},

	renderOutfit () {
		const el = this.part(".stylist-outfit");
		if (!el) return;
		const o = this.pair ? null : this.outfits[this.idx]; // the pairing QR takes the space
		if (!o) {
			el.hidden = true; // ambient: the stock modules and reminders only
			el.innerHTML = "";
			this.stopCycle();
			return;
		}
		const img = o.collage_url
			? `<img class="stylist-collage" alt="" src="${this.esc(o.collage_url)}">`
			: `<div class="stylist-grid n${Math.min(4, o.items.length)}">${o.items
				.slice(0, 4)
				.map((i) => (i.cutout_url ? `<img alt="" src="${this.esc(i.cutout_url)}">` : `<div class="stylist-noimg">${this.esc(i.name || i.slot)}</div>`))
				.join("")}</div>`;
		const dots = this.outfits.length > 1 ? `<div class="stylist-dots">${this.outfits.map((_, k) => `<span class="${k === this.idx ? "on" : ""}"></span>`).join("")}</div>` : "";
		el.innerHTML = `
			<div class="stylist-label">Today's outfit${this.outfits.length > 1 ? ` · ${this.idx + 1} of ${this.outfits.length}` : ""}</div>
			<div class="stylist-card">${img}</div>
			${this.config.showReason && o.reasoning ? `<div class="stylist-reason">${this.esc(o.reasoning)}</div>` : ""}
			${dots}`;
		el.hidden = false;
		el.querySelectorAll("img").forEach((im) => {
			im.addEventListener("error", () => {
				im.replaceWith(Object.assign(document.createElement("div"), { className: "stylist-noimg" }));
				this.sendSocketNotification("REFRESH_OUTFITS"); // expired link: fetch fresh ones
			}, { once: true });
		});
		if (!this.isOff && o.id) this.sendSocketNotification("SHOWN", { id: o.id });
		if (!this.cycleTimer && this.outfits.length > 1 && this.config.cycleInterval > 0) {
			this.cycleTimer = setInterval(() => {
				if (this.isOff || this.busy()) return;
				this.idx = (this.idx + 1) % this.outfits.length;
				el.classList.add("fading");
				setTimeout(() => {
					this.renderOutfit();
					el.classList.remove("fading");
				}, 800);
			}, this.config.cycleInterval);
		}
	},

	/* ---------- reminders ---------- */

	renderReminders () {
		const el = this.part(".stylist-reminders");
		if (!el) return;
		const list = ((this.today && this.today.reminders) || []).filter((r) => !r.completed).slice(0, this.config.maxReminders);
		if (!this.config.showReminders || !list.length) {
			el.hidden = true;
			return;
		}
		const fmt = (iso) => {
			if (!iso) return "";
			const d = new Date(iso);
			const now = new Date();
			const sameDay = d.toDateString() === now.toDateString();
			const t = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
			return sameDay ? t : `${d.toLocaleDateString([], { weekday: "short" })} ${t}`;
		};
		const overdue = (iso) => iso && new Date(iso).getTime() < Date.now();
		el.innerHTML = `<div class="stylist-label">Reminders</div><ul>${list
			.map((r) => `<li><span class="t">${this.esc(r.title)}</span>${r.due ? `<span class="due ${overdue(r.due) ? "over" : ""}">${this.esc(fmt(r.due))}</span>` : ""}</li>`)
			.join("")}</ul>`;
		el.hidden = false;
	},

	/* ---------- status ---------- */

	ago (iso) {
		if (!iso) return "never";
		const m = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
		if (m < 1) return "just now";
		if (m < 60) return `${m} min ago`;
		const h = Math.round(m / 60);
		return h < 36 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
	},

	renderStatus () {
		const el = this.part(".stylist-status");
		if (!el) return;
		const bits = [];
		if (this.online === false) bits.push(`<span class="warn">● Stylist offline${this.outfits.length ? " · showing earlier data" : ""}</span>`);
		const stale = new Set((this.today && this.today.stale) || []);
		const st = this.status;
		if (st) {
			if (st.weather && st.weather.stale) stale.add("weather");
			Object.entries(st.calendars || {}).forEach(([, c]) => c.configured && c.stale && stale.add("calendar"));
		}
		if (this.today && this.today.date) {
			const local = new Date();
			const todayStr = `${local.getFullYear()}-${String(local.getMonth() + 1).padStart(2, "0")}-${String(local.getDate()).padStart(2, "0")}`;
			if (this.today.date < todayStr) stale.add("today's plan");
		}
		if (stale.size) bits.push(`<span class="warn">Out of date: ${[...stale].map((s) => this.esc(s)).join(", ")}</span>`);
		const rs = this.today && this.today.last_sync && this.today.last_sync.reminders;
		if (rs) {
			const old = Date.now() - new Date(rs).getTime() > this.config.staleAfterHours * 3600 * 1000;
			bits.push(`<span class="${old ? "warn" : ""}">Reminders synced ${this.esc(this.ago(rs))}</span>`);
		}
		if (this.today && this.today.spend_mode === "blocked") bits.push("<span class=\"warn\">AI budget reached · simple suggestions</span>");
		el.innerHTML = bits.join("<span class=\"sep\"> · </span>");
	},

	/* ---------- pairing ---------- */

	renderPair () {
		const el = this.part(".stylist-pair");
		if (!el) return;
		clearInterval(this.pairTimer);
		this.renderOutfit();
		if (!this.pair) {
			el.hidden = true;
			el.innerHTML = "";
			return;
		}
		const p = this.pair;
		el.innerHTML = `
			<div class="stylist-label">Pair your phone</div>
			<div class="stylist-qr"><img alt="Pairing QR code" src="${this.esc(p.qr)}"></div>
			<div class="stylist-pair-text">Scan with the iPhone Camera app</div>
			<div class="stylist-code">${this.esc(p.code.replace(/(.{4})/, "$1 "))}</div>
			<div class="stylist-pair-exp"></div>`;
		el.hidden = false;
		const exp = el.querySelector(".stylist-pair-exp");
		const tick = () => {
			const s = Math.max(0, Math.round((p.expiresAt - Date.now()) / 1000));
			exp.textContent = `Code expires in ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
			if (s === 0) {
				clearInterval(this.pairTimer);
				// The unpaired QR renews itself; one shown on request just goes away.
				if (this.config.pairWhenUnpaired && !p.forced) this.sendSocketNotification("PAIR_REQUEST");
				else {
					this.pair = null;
					this.renderPair();
				}
			}
		};
		tick();
		this.pairTimer = setInterval(tick, 1000);
	},

	/* ---------- capture ---------- */

	renderCapture () {
		this.ensureBodyLayers();
		const c = this.capture || { state: "idle" };
		const s = c.state || "idle";
		// Amber reminder whenever the camera is uncovered outside an active shot.
		const activeShot = ["cover_wait", "preview", "countdown", "flash", "quality_check", "review"].includes(s);
		this.banner.hidden = !((this.coverOpen && !activeShot) || s === "cover_reminder");
		if (s === "idle" || s === "cover_reminder") {
			this.overlay.hidden = true;
			this.overlay.className = "stylist-capture";
			return;
		}
		this.overlay.hidden = false;
		this.overlay.className = `stylist-capture s-${s}`;
		const msg = c.message ? `<div class="stylist-cap-sub">${this.esc(c.message)}</div>` : "";
		const outline = `
			<svg class="stylist-outline" viewBox="0 0 400 520" aria-hidden="true">
				<ellipse cx="200" cy="120" rx="78" ry="96"/>
				<path d="M40 520 C40 360 90 270 200 262 C310 270 360 360 360 520"/>
			</svg>`;
		let html = "";
		switch (s) {
			case "cover_wait":
				html = `<div class="stylist-cap-icon">⬆</div><div class="stylist-cap-title">Slide the camera cover open</div>${msg}`;
				break;
			case "preview":
				html = `${outline}<div class="stylist-cap-title">Stand in the outline</div>${msg}`;
				break;
			case "countdown":
				html = `${outline}<div class="stylist-count">${this.esc(c.seconds_left != null ? c.seconds_left : "")}</div>`;
				break;
			case "flash":
				html = "";
				break;
			case "quality_check":
				html = `<div class="stylist-spinner"></div><div class="stylist-cap-title">Checking the photo…</div>${msg}`;
				break;
			case "review":
				html = `<div class="stylist-review">${c.review_url ? `<img alt="" src="${this.esc(c.review_url)}">` : ""}</div>
					<div class="stylist-cap-title">Keep or retake on your phone</div>${msg}`;
				break;
			default:
				html = `<div class="stylist-cap-title">${this.esc(c.message || "")}</div>`;
		}
		this.overlay.innerHTML = html;
	}
});
