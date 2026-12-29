// E8.8b (D48): Overview status row model, Greeks used/cap, and the "Orders today" grep.
import { describe, expect, it } from "vitest";

import { accountLabel, envLabel, haltLines, haltWhen, shortAge, statusRow, statusWord, stripTone, usedOfCap, type Overview } from "./overview";

const NOW = Date.parse("2026-09-28T19:40:00Z"); // Mon 15:40 ET
const min = (m: number) => new Date(NOW - m * 60_000).toISOString();
const sec = (s: number) => new Date(NOW - s * 1000).toISOString();

function status(over: Partial<Overview["status"]> = {}): Pick<Overview, "status"> {
  return {
    status: {
      halted: false,
      halt: null,
      active_halts: 0,
      opens_only: false,
      tick_at: min(3),
      tick_status: "ok",
      health_at: min(7),
      health_status: "ok",
      alerts: [],
      order_budget: { used: 8, limit: 200, tier: "normal", as_of: min(2) },
      sessions: 7,
      sessions_since: "2026-09-18",
      ...over,
    },
  };
}

const CTX = { now: NOW, tickS: 300, healthS: 1800, env: "paper", accountProfile: "cash_debit" };

describe("E8.8b status row", () => {
  it("has the fixed slot order and plain `label value` text", () => {
    const row = statusRow(status(), CTX);
    // D92: Account · Trading (sessions) · Orders · Tick (minutes) · Health · Alerts.
    expect(row.map((s) => s.key)).toEqual(["account", "trading", "orders", "tick", "health", "alerts"]);
    expect(row.map((s) => `${s.label} ${s.value}`.trim())).toEqual([
      "Paper Trade · Arc Investor",
      "Trading Enabled (7)",
      "Orders 8/200",
      "Tick 3m",
      "Health OK 7m",
      "Alerts 0",
    ]);
    expect(row[0]?.title).toContain("cash_debit");
    expect(row[1]?.title).toContain("7 trading sessions since 2026-09-18");
    expect(row.every((s) => s.tone === "ok" || s.key === "account")).toBe(true);
  });

  it("names an arm by its treatment, and drops the count when it is unknown", () => {
    const arm = statusRow(status(), { ...CTX, account: "XP-12 · T1" });
    expect(arm[0]?.value).toBe("Paper Trade · XP-12 · T1");
    expect(arm.some((s) => /Control/.test(`${s.label} ${s.value} ${s.title}`))).toBe(false);
    expect(accountLabel("paper")).toBe("Paper Trade · Arc Investor");
    const none = statusRow(status({ sessions: null, sessions_since: null }), CTX);
    expect(none[1]?.value).toBe("Enabled");
    expect(statusRow(status({ sessions: 0 }), CTX)[1]?.value).toBe("Enabled (0)");
  });

  it("tick age in minutes only (D92 rev)", () => {
    expect(statusRow(status({ tick_at: sec(247) }), CTX)[3]).toMatchObject({ key: "tick", value: "4m" });
    expect(statusRow(status({ tick_at: sec(42) }), CTX)[3]).toMatchObject({ key: "tick", value: "now" });
  });

  it("a halt replaces slot 1 with HALTED + reason + age", () => {
    const row = statusRow(
      status({
        halted: true,
        active_halts: 2,
        halt: { id: "h", kind: "manual", reason: "reconcile mismatch", actor: "arc:reconcile", at: min(70), active: true },
      } as Partial<Overview["status"]>),
      CTX,
    );
    expect(row).toHaveLength(6);
    expect(row[0]?.key).toBe("account");
    expect(row[1]).toMatchObject({ key: "trading", label: "HALTED", value: "1h", tone: "neg", detail: "reconcile mismatch · at 14:30 ET" });
    expect(row[1]?.title).toContain("arc:reconcile");
    expect(row[1]?.title).toContain("2 active");
  });

  it("E3.9: an opens-only daily-loss halt reads `Opens halted` (warn) with when + live day P&L", () => {
    const halt = {
      id: "h", kind: "daily_loss", scope: "opens", reason: "day loss 3.01% >= 3.00% on 2 ticks",
      actor: "arc:daily-loss", at: "2026-10-16T18:00:00Z", active: true,
    };
    const o = {
      ...status({ halted: true, active_halts: 1, opens_only: true, halt } as Partial<Overview["status"]>),
      day_pnl: { day_pct: -0.0277 } as Overview["day_pnl"],
    };
    const row = statusRow(o, CTX);
    expect(row[1]).toMatchObject({
      key: "trading",
      label: "Opens halted",
      tone: "warn",
      opensOnly: true,
      detail: "day loss 3.01% >= 3.00% on 2 ticks · at 14:00 ET · now -2.77%",
    });
    expect(row[1]?.title).toContain("exits still run");
    expect(stripTone(o)).toBe("warn");
    expect(haltWhen("2026-10-16T18:00:00Z", null)).toBe("at 14:00 ET");
    expect(haltWhen(null, undefined)).toBe("");
    // a full (manual) halt keeps HALTED / neg
    const full = statusRow(
      status({ halted: true, active_halts: 1, opens_only: false, halt: { ...halt, scope: "all" } } as Partial<Overview["status"]>),
      CTX,
    );
    expect(full[1]).toMatchObject({ label: "HALTED", tone: "neg" });
  });

  it("E34.4: with two halts, every one is listed with scope, reason, actor and start", () => {
    const h = { id: "a", kind: "manual", scope: "all", reason: "mismatch", actor: "arc:reconcile", at: min(70), active: true };
    const s = status({
      halted: true, active_halts: 2, halt: h, halts: [h, { ...h, id: "b", scope: "opens", reason: "not flat", actor: "arc:expiry" }],
    } as Partial<Overview["status"]>).status;
    expect(haltLines(s).map((l) => l.text)).toEqual([
      "Everything (exits too) · mismatch · arc:reconcile · since Mon 09-28 14:30",
      "Opens only (exits run) · not flat · arc:expiry · since Mon 09-28 14:30",
    ]);
    expect(haltLines({ ...s, halts: [h] } as Overview["status"])).toEqual([]);
  });

  it("stale or non-ok heartbeats turn --warn (no pill), with the threshold in the title", () => {
    const row = statusRow(status({ tick_at: min(16), health_at: min(95) }), CTX);
    expect(row[3]).toMatchObject({ key: "tick", value: "16m", tone: "warn" });
    expect(row[3]?.title).toContain("stale (after 15m)");
    expect(row[4]).toMatchObject({ key: "health", value: "OK 1h", tone: "warn" });
    const bad = statusRow(status({ tick_status: "partial" }), CTX);
    expect(bad[3]).toMatchObject({ value: "Partial 3m", tone: "warn" });
    const failed = statusRow(status({ health_status: "failed", health_at: min(25) }), CTX);
    expect(`${failed[4]?.label} ${failed[4]?.value}`).toBe("Health Failed 25m");
    const none = statusRow(status({ tick_at: null }), CTX);
    expect(none[3]).toMatchObject({ value: "No data", tone: "none" });
  });

  it("alerts count, and the order tier only when it is not normal", () => {
    const alert = { kind: "missed_window", key: "k", message: "m", opened_at: min(5) };
    const row = statusRow(status({ alerts: [alert, { ...alert, key: "k2" }] }), CTX);
    expect(row[5]).toMatchObject({ key: "alerts", value: "2", tone: "warn" });
    const tier = statusRow(status({ order_budget: { used: 182, limit: 200, tier: "throttled", as_of: null } }), CTX);
    expect(tier[2]).toMatchObject({ label: "Orders", value: "182/200 · Throttled", tone: "warn" });
    const missing = statusRow(status({ order_budget: null }), CTX);
    expect(missing[2]).toMatchObject({ value: "—", tone: "none" });
  });

  it("account slot: `<Env> Trade · Arc Investor`, the account profile only in the tooltip", () => {
    expect(envLabel("paper")).toBe("Paper Trade");
    expect(envLabel("live")).toBe("Live Trade");
    expect(envLabel(undefined)).toBe("");
    expect(statusRow(status(), { now: NOW })[0]).toMatchObject({ key: "account", value: "Arc Investor", tone: "none" });
  });

  it("heartbeat status words", () => {
    expect(statusWord("ok")).toBe("OK");
    expect(statusWord("failed")).toBe("Failed");
    expect(statusWord("no_data")).toBe("No Data");
    expect(statusWord(null)).toBe("?");
  });

  it("short ages", () => {
    expect(shortAge(min(0), NOW)).toBe("now");
    expect(shortAge(min(3), NOW)).toBe("3m");
    expect(shortAge(min(60 * 26), NOW)).toBe("1d");
    expect(shortAge(null, NOW)).toBe("—");
  });

  it("Greeks rows read used / cap", () => {
    expect(usedOfCap("2.1", "300")).toBe("2.1 / 300");
    expect(usedOfCap("2.1", null)).toBe("2.1");
  });
});

// The status row says "Orders", never "Orders today" (owner, D48).
const SOURCES = import.meta.glob(["../**/*.ts", "../**/*.tsx", "!../**/*.test.ts", "!../lib/api.gen.ts"], {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

describe("E8.8b wording", () => {
  it('no "Orders today" string left in web/src', () => {
    expect(Object.keys(SOURCES).length).toBeGreaterThan(20);
    const hits = Object.entries(SOURCES)
      .filter(([file]) => !/\.test\.tsx?$/.test(file))
      .filter(([, src]) => /Orders today/i.test(src))
      .map(([f]) => f);
    expect(hits).toEqual([]);
  });
});
