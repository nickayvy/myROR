/* global Module */
/* MMM-NetPulse: the mirror's network panel, meant to sit under the clock.
 *
 * - A bandwidth chart like Task Manager's: receive (solid, filled) and send (dashed) over the
 *   last minute, scrolling smoothly, with an axis that rescales to a round number. Data:
 *   the Pi's own interface counters (/proc/net/dev via mirror-api), one sample a second.
 * - Device heartbeats: every connected screen and the audio source, judged by a φ-accrual
 *   failure detector on the server. Each dot pulses when a heartbeat lands; the state is
 *   written out (alive / suspect / down / left), never shown by colour alone.
 *
 * Light on pure black for two-way glass. Drawing stops while the module is hidden.
 */
Module.register("MMM-NetPulse", {
	defaults: {
		apiHost: "127.0.0.1",
		apiPort: 8000,
		deviceName: "Mirror", // how this display appears in the device list
		showChart: true,
		showDevices: true,
		historySeconds: 60,
		smooth: true, // scroll continuously (≤30 fps); false = redraw once a second
		width: 480,
		chartHeight: 130,
		maxDevices: 6
	},

	getStyles () {
		return ["MMM-NetPulse.css"];
	},

	start () {
		this.samples = []; // {t, rx, tx} with t in server ms
		this.devices = [];
		this.iface = null;
		this.wifi = null;
		this.link = { online: false, rtt: null, offset: 0 };
		this.yMax = 100; // kbps, eased toward the target
		this.beats = new Map(); // device id -> beats seen, to pulse on change
		this.raf = null;
		this.lastFrame = 0;
		this.hidden = false;
		this.root = null;
		this.sendSocketNotification("INIT", {
			apiHost: this.config.apiHost,
			apiPort: this.config.apiPort,
			deviceName: this.config.deviceName
		});
	},

	socketNotificationReceived (n, p) {
		if (n === "LINK") {
			this.link = p;
			this.renderHeader();
		} else if (n === "SNAPSHOT") {
			this.iface = p.iface;
			this.samples = (p.history || []).map((s) => this.point(s));
			const last = (p.history || []).slice(-1)[0];
			this.wifi = last ? last.wifi : null;
			this.setDevices(p.devices || []);
			this.renderHeader();
			this.kick();
		} else if (n === "SAMPLE") {
			this.iface = p.iface;
			this.wifi = p.wifi;
			this.samples.push(this.point(p));
			const keep = (this.config.historySeconds + 5) * 1000;
			const newest = p.t;
			while (this.samples.length && newest - this.samples[0].t > keep) this.samples.shift();
			this.setDevices(p.devices || []);
			this.renderHeader();
			this.kick();
		} else if (n === "DEVICES") {
			this.setDevices(p || []);
		}
	},

	point (s) {
		return { t: s.t, rx: s.rx_kbps || 0, tx: s.tx_kbps || 0, err: s.errors || 0 };
	},

	suspend () {
		this.hidden = true;
		cancelAnimationFrame(this.raf);
		this.raf = null;
	},

	resume () {
		this.hidden = false;
		this.kick();
	},

	/* ---------- DOM ---------- */

	getDom () {
		if (this.root) return this.root;
		const c = this.config;
		const root = document.createElement("div");
		root.className = "netpulse";
		root.style.width = `${c.width}px`;
		root.innerHTML = `
			<div class="np2-head">
				<span class="np2-title">Network</span>
				<span class="np2-iface"></span>
			</div>
			<div class="np2-rates">
				<span class="np2-rx"><i class="np2-key rx"></i>Receive <b>—</b></span>
				<span class="np2-tx"><i class="np2-key tx"></i>Send <b>—</b></span>
			</div>
			<div class="np2-chart"${c.showChart ? "" : " hidden"}>
				<canvas></canvas>
				<span class="np2-idle" hidden>Idle · no traffic</span>
				<span class="np2-ymax"></span>
				<span class="np2-span">${c.historySeconds} seconds</span>
			</div>
			<ul class="np2-devices"${c.showDevices ? "" : " hidden"}></ul>
			<div class="np2-more" hidden></div>`;
		const canvas = root.querySelector("canvas");
		const dpr = window.devicePixelRatio || 1;
		canvas.width = Math.round(c.width * dpr);
		canvas.height = Math.round(c.chartHeight * dpr);
		canvas.style.width = `${c.width}px`;
		canvas.style.height = `${c.chartHeight}px`;
		this.root = root;
		this.canvas = canvas;
		this.renderHeader();
		this.renderDevices();
		this.kick();
		return root;
	},

	q (sel) {
		return this.root ? this.root.querySelector(sel) : null;
	},

	fmtRate (kbps) {
		if (kbps == null || !isFinite(kbps)) return "—";
		if (kbps < 1) return `${Math.round(kbps * 1000)} bps`;
		if (kbps < 1000) return `${kbps < 10 ? kbps.toFixed(1) : Math.round(kbps)} Kbps`;
		const m = kbps / 1000;
		return `${m < 10 ? m.toFixed(1) : Math.round(m)} Mbps`;
	},

	renderHeader () {
		if (!this.root) return;
		const last = this.samples[this.samples.length - 1];
		const parts = [];
		if (this.iface) parts.push(this.iface);
		if (this.wifi && this.wifi.signal_dbm != null) parts.push(`Wi-Fi ${Math.round(this.wifi.signal_dbm)} dBm`);
		if (!this.link.online) parts.push("mirror-api unreachable");
		else if (this.link.rtt != null) parts.push(`${Math.round(this.link.rtt)} ms to API`);
		this.q(".np2-iface").textContent = parts.join(" · ");
		this.q(".np2-iface").classList.toggle("bad", !this.link.online);
		this.q(".np2-rx b").textContent = last ? this.fmtRate(last.rx) : "—";
		this.q(".np2-tx b").textContent = last ? this.fmtRate(last.tx) : "—";
	},

	/* ---------- devices ---------- */

	setDevices (list) {
		this.devices = list;
		this.renderDevices();
	},

	describe (d) {
		const bits = [];
		if (d.state === "left") bits.push("closed the connection");
		else if (d.state === "idle") bits.push("paused");
		else if (d.state === "connected") bits.push("no heartbeat");
		else if (d.last_heard_ms != null && d.state !== "alive") bits.push(`silent ${(d.last_heard_ms / 1000).toFixed(1)} s`);
		if (d.phi != null && d.state !== "left") bits.push(`φ ${d.phi < 10 ? d.phi.toFixed(1) : Math.round(d.phi)}`);
		if (d.rtt_ms != null && d.state === "alive") bits.push(`${d.rtt_ms < 10 ? d.rtt_ms.toFixed(1) : Math.round(d.rtt_ms)} ms`);
		return bits.join(" · ");
	},

	renderDevices () {
		const ul = this.q(".np2-devices");
		if (!ul) return;
		const max = Math.max(1, this.config.maxDevices);
		let list = this.devices;
		if (list.length > max) {
			// never hide a suspect/down device behind healthy ones; keep the server's order
			const rank = (d) => (d.state === "suspect" || d.state === "down" ? 0 : d.state === "left" ? 2 : 1);
			const keep = new Set(list.map((d, i) => ({ d, i })).sort((a, b) => rank(a.d) - rank(b.d) || a.i - b.i).slice(0, max).map((o) => o.d));
			list = list.filter((d) => keep.has(d));
		}
		const more = this.q(".np2-more");
		if (more) {
			const n = this.devices.length - list.length;
			more.hidden = n <= 0;
			more.textContent = n > 0 ? `+${n} more device${n === 1 ? "" : "s"}` : "";
		}
		const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[ch]));
		const label = { alive: "alive", suspect: "suspect", down: "down", left: "left", connected: "connected", idle: "idle" };
		const seen = new Set();
		for (const d of list) {
			seen.add(d.id);
			let li = ul.querySelector(`li[data-id="${CSS.escape(d.id)}"]`);
			if (!li) {
				li = document.createElement("li");
				li.dataset.id = d.id;
				li.innerHTML = "<i class=\"np2-dot\"></i><span class=\"np2-name\"></span><span class=\"np2-state\"></span><span class=\"np2-detail\"></span>";
				ul.appendChild(li);
			}
			li.className = `st-${d.state} kind-${d.kind}`;
			li.querySelector(".np2-name").innerHTML = esc(d.name) + (d.kind === "source" ? " <small>audio</small>" : "");
			li.querySelector(".np2-state").textContent = label[d.state] || d.state;
			li.querySelector(".np2-detail").textContent = this.describe(d);
			const prev = this.beats.get(d.id);
			if (prev !== undefined && d.beats > prev) {
				const dot = li.querySelector(".np2-dot");
				dot.classList.remove("pulse");
				void dot.offsetWidth; // restart the animation
				dot.classList.add("pulse");
			}
			this.beats.set(d.id, d.beats);
		}
		ul.querySelectorAll("li").forEach((li) => {
			if (!seen.has(li.dataset.id)) {
				li.remove();
				this.beats.delete(li.dataset.id);
			}
		});
		// keep server order
		list.forEach((d) => ul.appendChild(ul.querySelector(`li[data-id="${CSS.escape(d.id)}"]`)));
	},

	/* ---------- chart ---------- */

	kick () {
		if (this.hidden || !this.canvas || !this.config.showChart) return;
		if (!this.config.smooth) {
			this.draw(performance.now());
			return;
		}
		if (!this.raf) this.raf = requestAnimationFrame((ts) => this.frame(ts));
	},

	frame (ts) {
		this.raf = null;
		if (this.hidden) return;
		if (ts - this.lastFrame >= 33) { // ≤30 fps is plenty for a 1 Hz series
			this.lastFrame = ts;
			this.draw(ts);
		}
		this.raf = requestAnimationFrame((t) => this.frame(t));
	},

	niceMax (v) {
		const floor = 50; // Kbps: an idle link still gets a readable scale
		const x = Math.max(floor, v * 1.15);
		const p = 10 ** Math.floor(Math.log10(x));
		for (const m of [1, 2, 5, 10]) if (x <= m * p) return m * p;
		return 10 * p;
	},

	draw () {
		const cv = this.canvas;
		const ctx = cv.getContext("2d");
		const dpr = window.devicePixelRatio || 1;
		const W = cv.width / dpr, H = cv.height / dpr;
		ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
		ctx.clearRect(0, 0, W, H);

		const span = this.config.historySeconds * 1000;
		// "now" on the server clock, one sample behind so the newest point slides in
		const now = Date.now() + (this.link.offset || 0) - 1000;
		const x = (t) => W - ((now - t) / span) * W;
		const vis = this.samples.filter((s) => now - s.t <= span + 2000);
		// scale to what is on screen, so the axis doesn't move for a peak that is still off-edge
		const peak = vis.reduce((m, s) => (s.t > now || now - s.t > span ? m : Math.max(m, s.rx, s.tx)), 0);
		const target = this.niceMax(peak);
		this.yMax += (target - this.yMax) * (this.config.smooth ? 0.08 : 1);
		if (Math.abs(target - this.yMax) < target * 0.002) this.yMax = target;
		const y = (v) => H - 3 - (Math.min(v, this.yMax * 1.05) / this.yMax) * (H - 6); // 3 px clear of the frame

		// grid: 4 rows, and columns every 10 s that scroll with the data (like Task Manager)
		ctx.strokeStyle = "rgba(255,255,255,0.09)";
		ctx.lineWidth = 1;
		ctx.beginPath();
		for (let i = 1; i < 4; i++) {
			const gy = Math.round((H * i) / 4) + 0.5;
			ctx.moveTo(0, gy);
			ctx.lineTo(W, gy);
		}
		const step = 10000;
		for (let t = Math.floor(now / step) * step; now - t <= span; t -= step) {
			const gx = x(t); // unrounded: the grid scrolls as smoothly as the data
			ctx.moveTo(gx, 0);
			ctx.lineTo(gx, H);
		}
		ctx.stroke();
		ctx.strokeStyle = "rgba(255,255,255,0.22)";
		ctx.strokeRect(0.5, 0.5, W - 1, H - 1);

		// a gap longer than 2.5 s (nobody was watching, API down) is a break, not a straight line
		const segs = [];
		vis.forEach((s, i) => {
			if (i && s.t - vis[i - 1].t <= 2500) segs[segs.length - 1].push(s);
			else segs.push([s]);
		});
		const path = (seg, k) => seg.forEach((s, i) => (i ? ctx.lineTo(x(s.t), y(s[k])) : ctx.moveTo(x(s.t), y(s[k]))));
		const many = segs.filter((seg) => seg.length > 1);
		if (many.length) {
			// receive: filled area + solid line
			ctx.fillStyle = "rgba(255,255,255,0.10)";
			many.forEach((seg) => {
				ctx.beginPath();
				ctx.moveTo(x(seg[0].t), H);
				seg.forEach((s) => ctx.lineTo(x(s.t), y(s.rx)));
				ctx.lineTo(x(seg[seg.length - 1].t), H);
				ctx.closePath();
				ctx.fill();
			});
			ctx.beginPath();
			many.forEach((seg) => path(seg, "rx"));
			ctx.strokeStyle = "rgba(240,240,240,0.95)";
			ctx.lineWidth = 2;
			ctx.lineJoin = "round";
			ctx.stroke();
			// send: dashed
			ctx.beginPath();
			many.forEach((seg) => path(seg, "tx"));
			ctx.setLineDash([5, 4]);
			ctx.strokeStyle = "rgba(190,190,190,0.95)";
			ctx.lineWidth = 1.6;
			ctx.stroke();
			ctx.setLineDash([]);
			// interface errors/drops: small ticks on the baseline
			ctx.fillStyle = "rgba(255,138,128,0.9)";
			vis.forEach((s) => s.err > 0 && ctx.fillRect(x(s.t) - 1, H - 8, 2, 5));
		}
		// the label follows the scale once it has (nearly) arrived, never a half-eased number
		if (Math.abs(target - this.yMax) <= target * 0.05) this.labelMax = target;
		const lab = this.q(".np2-ymax");
		const text = this.fmtRate(this.labelMax || target);
		if (lab && lab.textContent !== text) lab.textContent = text;
		const idle = this.q(".np2-idle");
		if (idle) idle.hidden = !(this.samples.length && peak < 1);
	}
});
