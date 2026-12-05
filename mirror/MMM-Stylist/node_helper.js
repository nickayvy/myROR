/* MMM-Stylist node_helper: the only part that talks to mirror-api.
 *
 * Runs on the Pi, so every request is from 127.0.0.1 and needs no token (HANDOFF A8).
 * Uses Node's built-in fetch and WebSocket (Node >= 22). Never throws into MagicMirror:
 * when the API is down it reports OFFLINE and retries with backoff.
 *
 * Database etiquette (HANDOFF A3): nothing here polls the API on a timer while idle.
 * GET /api/today is served from memory; outfits (which read the database and carry
 * 15-minute image links) are fetched on connect, on `today.updated`, when someone walks
 * up after a while, and when an image link has expired.
 */
const NodeHelper = require("node_helper");
const Log = require("logger");

const OUTFIT_REFRESH_AFTER_MS = 10 * 60 * 1000; // image links last 15 min
const SHOWN_REPEAT_MS = 30 * 60 * 1000; // report the same outfit as shown at most this often

module.exports = NodeHelper.create({
	start () {
		this.cfg = null;
		this.ws = null;
		this.attempt = 0;
		this.retryTimer = null;
		this.pingTimer = null;
		this.online = false;
		this.outfitsAt = 0;
		this.lastShown = new Map();
		this.lastImageRefresh = 0;
		this.state = { today: null, outfits: null, status: null, capture: { state: "idle" }, cover: null, present: null, np: null, npStats: null };
		this.syncTimer = null;
		this.clock = { offset: 0, rtt: null, samples: [] };
	},

	stop () {
		clearTimeout(this.retryTimer);
		clearInterval(this.pingTimer);
		clearInterval(this.syncTimer);
		try { this.ws && this.ws.close(); } catch (e) { /* ignore */ }
	},

	base () {
		return `http://${this.cfg.apiHost}:${this.cfg.apiPort}`;
	},

	async api (path, opts = {}) {
		const ctrl = new AbortController();
		const t = setTimeout(() => ctrl.abort(), opts.timeout || 8000);
		try {
			const res = await fetch(this.base() + path, {
				method: opts.method || "GET",
				headers: opts.body !== undefined ? { "Content-Type": "application/json" } : {},
				body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
				signal: ctrl.signal
			});
			if (res.status === 204) return null;
			const text = await res.text();
			const data = text ? JSON.parse(text) : null;
			if (!res.ok) {
				const err = new Error(`${path} -> ${res.status}`);
				err.status = res.status;
				throw err;
			}
			return data;
		} finally {
			clearTimeout(t);
		}
	},

	/** Links the API returns relative to itself (e.g. /api/capture/{id}/image, local-storage
	 * /api/files/...) must point at the API, not at MagicMirror's own server. */
	abs (url) {
		return typeof url === "string" && url.startsWith("/") ? (this.cfg.browserApiBase || this.base()) + url : url;
	},

	fixOutfits (payload) {
		const outfits = ((payload && payload.outfits) || []).map((o) => ({
			...o,
			collage_url: this.abs(o.collage_url),
			items: (o.items || []).map((i) => ({ ...i, cutout_url: this.abs(i.cutout_url) }))
		}));
		return { ...payload, outfits };
	},

	send (type, payload) {
		this.sendSocketNotification(type, payload);
	},

	setOnline (online) {
		if (online !== this.online) {
			this.online = online;
			this.send("ONLINE", { online, at: Date.now() });
		}
	},

	socketNotificationReceived (n, payload) {
		if (n === "INIT") {
			const first = !this.cfg;
			this.cfg = payload;
			if (first) this.connect();
			else this.pushAll(); // a browser reloaded: give it the current picture
		} else if (n === "SHOWN") {
			void this.reportShown(payload.id);
		} else if (n === "PAIR_REQUEST") {
			void this.pairCode(!!(payload && payload.forced));
		} else if (n === "REFRESH_OUTFITS") {
			if (Date.now() - this.lastImageRefresh > 60 * 1000) {
				this.lastImageRefresh = Date.now();
				void this.loadOutfits();
			}
		}
	},

	pushAll () {
		this.send("ONLINE", { online: this.online, at: Date.now() });
		const s = this.state;
		if (s.today) this.send("TODAY", s.today);
		if (s.outfits) this.send("OUTFITS", s.outfits);
		if (s.status) this.send("STATUS", s.status);
		this.send("CAPTURE", s.capture);
		if (s.cover !== null) this.send("COVER", { open: s.cover });
		if (s.present !== null) this.send("PRESENCE", { present: s.present });
		if (s.np) this.send("NP_STATE", { state: s.np, offset: this.clock.offset });
		if (s.npStats) this.send("NP_STATS", s.npStats);
	},

	wsSend (msg) {
		try {
			if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(msg));
		} catch (e) { /* closed under us; onclose reconnects */ }
	},

	/* NTP-style probes (see mirror_api/routers/ws.py). The Pi's own clock is the server's,
	   so the offset is ~0 here; the RTT still shows up in every client's stats. */
	timeSync () {
		for (let i = 0; i < 3; i++) setTimeout(() => this.wsSend({ type: "time.sync", t0: Date.now() }), i * 150);
	},

	onTimeSync (d) {
		const t3 = Date.now();
		const rtt = t3 - d.t0 - (d.t2 - d.t1);
		if (!(rtt >= 0) || rtt > 30000) return;
		const offset = ((d.t1 - d.t0) + (d.t2 - t3)) / 2;
		const c = this.clock;
		c.samples = c.samples.concat([{ rtt, offset }]).slice(-12);
		const best = c.samples.reduce((a, b) => (b.rtt < a.rtt ? b : a));
		c.offset = best.offset;
		c.rtt = best.rtt;
		this.wsSend({ type: "time.report", rtt_ms: best.rtt, offset_ms: best.offset });
	},

	fixNowPlaying (np) {
		if (!np || !np.track) return np;
		return { ...np, track: { ...np.track, artwork_url: this.abs(np.track.artwork_url) } };
	},

	connect () {
		clearTimeout(this.retryTimer);
		const url = `ws://${this.cfg.apiHost}:${this.cfg.apiPort}/ws`;
		let ws;
		try {
			ws = new WebSocket(url);
		} catch (e) {
			this.schedule();
			return;
		}
		this.ws = ws;
		ws.onmessage = (ev) => {
			let msg;
			try { msg = JSON.parse(ev.data); } catch (e) { return; }
			this.onEvent(msg);
		};
		ws.onclose = () => {
			clearInterval(this.pingTimer);
			clearInterval(this.syncTimer);
			if (this.ws === ws) this.ws = null;
			this.setOnline(false);
			this.schedule();
		};
		ws.onerror = () => { /* onclose follows */ };
	},

	schedule () {
		clearTimeout(this.retryTimer);
		const delay = Math.min(60000, 1000 * 2 ** this.attempt) * (0.75 + Math.random() * 0.5);
		this.attempt = Math.min(this.attempt + 1, 6);
		this.retryTimer = setTimeout(() => this.connect(), delay);
	},

	async refreshAll () {
		await Promise.allSettled([this.loadToday(), this.loadOutfits(), this.loadStatus(), this.loadCapture(), this.checkPairing()]);
	},

	async loadToday () {
		try {
			this.state.today = await this.api("/api/today");
			this.send("TODAY", this.state.today);
		} catch (e) {
			Log.warn(`[MMM-Stylist] today: ${e.message}`);
		}
	},

	async loadOutfits () {
		try {
			this.state.outfits = this.fixOutfits(await this.api("/api/outfits"));
			this.outfitsAt = Date.now();
			this.send("OUTFITS", this.state.outfits);
		} catch (e) {
			Log.warn(`[MMM-Stylist] outfits: ${e.message}`);
		}
	},

	async loadStatus () {
		try {
			this.state.status = await this.api("/api/today/status");
			this.send("STATUS", this.state.status);
		} catch (e) {
			Log.warn(`[MMM-Stylist] status: ${e.message}`);
		}
	},

	async loadCapture () {
		try {
			const c = await this.api("/api/capture/current");
			if (c) this.onEvent({ type: "capture.state", data: c });
		} catch (e) {
			// 404 until the capture routes land; nothing to show.
		}
	},

	/** Show the pairing QR by itself when no phone has been paired yet. */
	async checkPairing () {
		if (this.cfg.pairWhenUnpaired === false) return;
		try {
			const devices = await this.api("/api/devices");
			if (!devices.some((d) => d.kind === "phone" && !d.revoked_at)) await this.pairCode();
		} catch (e) {
			Log.warn(`[MMM-Stylist] devices: ${e.message}`);
		}
	},

	/** forced: shown on request (POST /api/pair/show, STYLIST_SHOW_PAIRING) rather than
	 * because no phone is paired. A forced QR shows one code and goes away when it expires;
	 * the unpaired QR keeps renewing itself. */
	async pairCode (forced = false) {
		try {
			const body = this.cfg.phoneBaseUrl ? { base_url: this.cfg.phoneBaseUrl } : {};
			const r = await this.api("/api/pair/code", { method: "POST", body });
			this.send("PAIR", { code: r.code, qr: r.qr_png, url: r.pair_url, expiresAt: Date.now() + r.expires_in * 1000, forced });
		} catch (e) {
			Log.warn(`[MMM-Stylist] pair code: ${e.message}`);
		}
	},

	async reportShown (id) {
		const last = this.lastShown.get(id) || 0;
		if (Date.now() - last < SHOWN_REPEAT_MS) return;
		this.lastShown.set(id, Date.now());
		try {
			await this.api(`/api/outfits/${id}/shown`, { method: "POST" });
		} catch (e) {
			this.lastShown.delete(id);
			Log.warn(`[MMM-Stylist] shown: ${e.message}`);
		}
	},

	onEvent (msg) {
		const d = msg.data || {};
		switch (msg.type) {
			case "hello":
				this.attempt = 0;
				this.setOnline(true);
				clearInterval(this.pingTimer);
				this.pingTimer = setInterval(() => {
					try { this.ws && this.ws.send(JSON.stringify({ type: "ping" })); } catch (e) { /* ignore */ }
				}, 30000);
				void this.refreshAll();
				if (this.cfg.nowPlaying !== false) {
					this.wsSend({ type: "subscribe", topics: ["nowplaying"] });
					this.clock.samples = [];
					this.timeSync();
					clearInterval(this.syncTimer);
					this.syncTimer = setInterval(() => this.timeSync(), 30000);
				}
				break;
			case "time.sync":
				this.onTimeSync(d);
				break;
			case "nowplaying.state":
				this.state.np = this.fixNowPlaying(d);
				this.send("NP_STATE", { state: this.state.np, offset: this.clock.offset });
				break;
			case "nowplaying.stats":
				this.state.npStats = d;
				this.send("NP_STATS", d);
				break;
			case "today.updated":
				this.state.today = d;
				this.send("TODAY", d);
				// The pushed payload carries outfits with fresh collage links: use them
				// directly instead of reading the database again.
				if (Array.isArray(d.outfits) && d.outfits.length && d.outfits.every((o) => o.collage_url)) {
					this.state.outfits = this.fixOutfits({ outfits: d.outfits });
					this.outfitsAt = Date.now();
					this.send("OUTFITS", this.state.outfits);
				} else {
					void this.loadOutfits();
				}
				void this.loadStatus();
				break;
			case "outfits.updated":
			case "outfits.worn":
				void this.loadOutfits();
				break;
			case "capture.state":
				this.state.capture = { ...d, review_url: this.abs(d.review_url) };
				this.send("CAPTURE", this.state.capture);
				break;
			case "cover":
				this.state.cover = !!d.open;
				this.send("COVER", { open: !!d.open });
				break;
			case "presence":
				this.state.present = !!d.present;
				this.send("PRESENCE", { present: !!d.present });
				if (d.present && Date.now() - this.outfitsAt > OUTFIT_REFRESH_AFTER_MS) void this.loadOutfits();
				break;
			case "pair.show":
				void this.pairCode(true);
				break;
			case "pair.hide":
				this.send("PAIR_DONE", {});
				break;
			case "pair.done":
				this.send("PAIR_DONE", d);
				break;
			default:
				break;
		}
	}
});
