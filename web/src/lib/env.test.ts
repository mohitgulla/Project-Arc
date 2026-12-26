import { describe, expect, it } from "vitest";

import { keepWithinEnv, liveBannerText, namesView, parseView, searchWithView, withView, type View } from "./env";
import { accountLabel, prevCloseNote } from "./overview";

const PAPER: View = { arm: null, env: null };
const LIVE: View = { arm: null, env: "live" };

describe("the view in the URL (E29.5a)", () => {
  it("is paper unless ?env=live", () => {
    for (const s of ["", "?range=1W", "?env=paper", "?env=", "?env=prod"]) expect(parseView(s)).toEqual(PAPER);
    expect(parseView("?range=1W&env=live")).toEqual(LIVE);
    expect(parseView("?arm=XP-12:t1")).toEqual({ arm: "XP-12:t1", env: null });
  });
  it("knows when a link names a view", () => {
    expect(namesView("?range=1W")).toBe(false);
    expect(namesView("?env=paper")).toBe(true);
    expect(namesView("?arm=control")).toBe(true);
  });
  it("sets and clears its parameters, keeping the others", () => {
    expect(searchWithView("?range=1W", LIVE)).toBe("?range=1W&env=live");
    expect(searchWithView("?range=1W&arm=XP-12%3At1", LIVE)).toBe("?range=1W&env=live");
    expect(searchWithView("?range=1W&env=live", PAPER)).toBe("?range=1W");
    expect(searchWithView("?env=live", PAPER)).toBe("");
  });
});

describe("withView", () => {
  it("leaves paper Production queries unchanged and scopes the rest", () => {
    expect(withView({ range: "1D" }, PAPER)).toEqual({ range: "1D" });
    expect(withView({ range: "1D" }, LIVE)).toEqual({ range: "1D", env: "live" });
    expect(withView(undefined, { arm: "XP-12:t1", env: null })).toEqual({ arm: "XP-12:t1" });
  });
});

describe("keepWithinEnv", () => {
  it("never carries paper data into live, or back", () => {
    const key = (v: View) => ({ queryKey: [v, "overview"] });
    expect(keepWithinEnv(LIVE)("paper data", key(PAPER))).toBeUndefined();
    expect(keepWithinEnv(PAPER)("live data", key(LIVE))).toBeUndefined();
    expect(keepWithinEnv(LIVE)("live data", key(LIVE))).toBe("live data");
    expect(keepWithinEnv(PAPER)("arm data", key({ arm: "XP-12:t1", env: null }))).toBe("arm data");
    expect(keepWithinEnv(PAPER)(undefined, undefined)).toBeUndefined();
  });
});

describe("live labels", () => {
  it("names the live account, masked", () => {
    expect(accountLabel("live")).toBe("Live Trade · Arc Investor");
    expect(liveBannerText("••••1234")).toBe("Robinhood live account ••••1234");
    expect(liveBannerText(null)).toBe("Robinhood live account");
  });
  it("says where the start-of-day equity came from", () => {
    expect(prevCloseNote("venue_sod")?.text).toBe("prev close: Arc start-of-day reading");
    expect(prevCloseNote("broker_last_equity")?.text).toBe("prev close: broker");
    expect(prevCloseNote("arc_close")).toBeNull();
    expect(prevCloseNote(null)).toBeNull();
  });
});
