// φ-accrual failure detector (Hayashibara et al.), the same model the server uses in
// server/netmon/heartbeat.py. The phone runs one on the mirror's heartbeat acks, so it can
// tell "the mirror is slow" from "the mirror is gone" without a fixed timeout.
//   φ = -log10(P(next heartbeat arrives later than now | recent intervals))
export const SUSPECT_PHI = 1;
export const DOWN_PHI = 8;

export class PhiAccrual {
  private intervals: number[];
  last: number | null = null;
  samples = 0;
  constructor(
    expectedMs = 2000,
    private window = 100,
    private minStdMs = 400,
    private pauseMs = 1000,
  ) {
    const sd = expectedMs / 4;
    this.intervals = [expectedMs - sd, expectedMs + sd];
  }
  heartbeat(t: number): void {
    if (this.last !== null) {
      const gap = t - this.last;
      if (gap <= 0) return;
      this.intervals.push(gap);
      if (this.intervals.length > this.window) this.intervals.shift();
      this.samples++;
    }
    this.last = t;
  }
  get mean(): number {
    return this.intervals.reduce((a, b) => a + b, 0) / this.intervals.length;
  }
  get std(): number {
    const m = this.mean;
    return Math.sqrt(this.intervals.reduce((a, b) => a + (b - m) ** 2, 0) / this.intervals.length);
  }
  phi(t: number): number {
    if (this.last === null) return 0;
    const y = (t - this.last - this.mean - this.pauseMs) / Math.max(this.std, this.minStdMs);
    const a = y * (1.5976 + 0.070566 * y * y);
    return a > 0 ? (a + Math.log1p(Math.exp(-a))) / Math.LN10 : Math.log1p(Math.exp(a)) / Math.LN10;
  }
}

export type Health = "alive" | "suspect" | "down";
export function verdict(phi: number): Health {
  return phi >= DOWN_PHI ? "down" : phi >= SUSPECT_PHI ? "suspect" : "alive";
}
