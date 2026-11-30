/* MMM-NetPulse node_helper: one WebSocket to mirror-api on the same Pi (localhost, so no
 * token; HANDOFF A8). Subscribes to the "netmon" topic and sends a heartbeat every 2 s, so
 * the mirror itself appears as a device with a live φ-accrual detector. heartbeat.ack
 * gives the round trip and the server clock offset; if neither an ack nor a sample has
 * arrived for a while, mirror-api is reported as unreachable. Never throws into
 * MagicMirror: reconnects with jittered exponential backoff.
 */
const NodeHelper = require("node_helper");
const Log = require("logger");

const HEARTBEAT_MS = 2000;
const SERVER_SILENT_MS = 6000;

module.exports = NodeHelper.create({
	start () {
		this.cfg = null;
		this.ws = null;
		this.attempt = 0;
		this.retryTimer = null;
		this.beatTimer = null;
		this.watchTimer = null;
		this.seq = 0;
		this.lastHeard = 0;
		this.link = { online: false, rtt: null, offset: 0 };
		this.snapshot = null;
	},

	stop () {
		this.clearTimers();
		clearTimeout(this.retryTimer);
		try { this.ws && this.ws.close(1000); } catch (e) { /* ignore */ }
	},

	clearTimers () {
		clearInterval(this.beatTimer);
		clearInterval(this.watchTimer);
	},

	socketNotificationReceived (n, payload) {
		if (n !== "INIT") return;
		const first = !this.cfg;
		this.cfg = payload;
		if (first) this.connect();
		else {
			// a browser reloaded: give it the current picture
			this.send("LINK", this.link);
			if (this.snapshot) this.send("SNAPSHOT", this.snapshot);
		}
	},

	send (type, payload) {
		this.sendSocketNotification(type, payload);
	},

	wsSend (msg) {
		try {
			if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(msg));
		} catch (e) { /* onclose reconnects */ }
	},

	setLink (patch) {
		const next = { ...this.link, ...patch };
		if (next.online !== this.link.online || next.rtt !== this.link.rtt) this.send("LINK", next);
		this.link = next;
	},

	connect () {
		clearTimeout(this.retryTimer);
		let ws;
		try {
			ws = new WebSocket(`ws://${this.cfg.apiHost}:${this.cfg.apiPort}/ws`);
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
			this.clearTimers();
			if (this.ws === ws) this.ws = null;
			this.setLink({ online: false });
			this.schedule();
		};
		ws.onerror = () => { /* onclose follows */ };
	},

	schedule () {
		const delay = Math.min(30000, 1000 * 2 ** this.attempt) * (0.75 + Math.random() * 0.5);
		this.attempt = Math.min(this.attempt + 1, 6);
		this.retryTimer = setTimeout(() => this.connect(), delay);
	},

	beat () {
		this.wsSend({ type: "heartbeat", seq: ++this.seq, t: Date.now(), name: this.cfg.deviceName || "Mirror" });
	},

	onEvent (msg) {
		const d = msg.data || {};
		this.lastHeard = Date.now();
		switch (msg.type) {
			case "hello":
				this.attempt = 0;
				this.setLink({ online: true });
				this.wsSend({ type: "subscribe", topics: ["netmon"] });
				this.clearTimers();
				this.beat();
				this.beatTimer = setInterval(() => this.beat(), HEARTBEAT_MS);
				// mirror-api can hang without closing the socket: watch for silence too
				this.watchTimer = setInterval(() => {
					if (Date.now() - this.lastHeard > SERVER_SILENT_MS) {
						Log.warn("[MMM-NetPulse] mirror-api silent; reconnecting");
						this.setLink({ online: false });
						try { this.ws && this.ws.close(); } catch (e) { /* ignore */ }
					}
				}, 1000);
				break;
			case "heartbeat.ack":
				if (typeof d.t === "number" && typeof d.server_ms === "number") {
					const t3 = Date.now();
					const rtt = Math.max(0, t3 - d.t);
					this.setLink({ online: true, rtt, offset: d.server_ms - (d.t + t3) / 2 });
					this.wsSend({ type: "time.report", rtt_ms: rtt, offset_ms: this.link.offset });
				}
				break;
			case "netmon.snapshot":
				this.snapshot = d;
				this.send("SNAPSHOT", d);
				break;
			case "netmon.sample":
				if (this.snapshot) {
					this.snapshot.history = (this.snapshot.history || []).concat([d]).slice(-180);
					this.snapshot.devices = d.devices;
				}
				this.send("SAMPLE", d);
				break;
			case "netmon.devices":
				if (this.snapshot) this.snapshot.devices = d;
				this.send("DEVICES", d);
				break;
			default:
				break;
		}
	}
});
