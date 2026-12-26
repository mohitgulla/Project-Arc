import { expect, test, type Page } from "@playwright/test";

import { PHONE_75, PHONE_75_TAG, expectNoOverflow, expectTouchTargets } from "./mobile";

// E29.5a (D142): the paper / live switch, on the --live server (the Overview fixture as the
// paper store plus scripts/tower_fixture_live.py next to it).
const LIVE_URL = process.env.ARC_E2E_LIVE_URL ?? `http://127.0.0.1:${process.env.ARC_E2E_LIVE_PORT ?? "4186"}`;
const PAGES = ["/", "/trades", "/positions", "/performance", "/experiments", "/ops", "/ops/config"];

async function open(page: Page, url: string, theme: "light" | "dark" = "dark") {
  await page.addInitScript((t) => localStorage.setItem("arc.theme", t), theme);
  await page.goto(url);
}

test.describe("environment switch", () => {
  test.use({ baseURL: LIVE_URL, viewport: { width: 1440, height: 900 } });

  test("paper by default; live scopes every call and shows the banner; back returns", async ({ page }) => {
    const calls: URL[] = [];
    page.on("request", (r) => {
      const u = new URL(r.url());
      if (u.pathname.startsWith("/api/")) calls.push(u);
    });
    await open(page, "/");
    await expect(page.getByTestId("account-slot")).toHaveText("Paper Trade · Arc Investor");
    await expect(page.getByTestId("live-banner")).toHaveCount(0);
    expect(calls.filter((u) => u.searchParams.has("env"))).toEqual([]);
    calls.length = 0;
    await page.getByTestId("env-switch").getByRole("button", { name: "LIVE" }).click();
    await expect(page).toHaveURL(/[?&]env=live/);
    await expect(page.getByTestId("account-slot")).toHaveText("Live Trade · Arc Investor");
    await expect(page.getByTestId("live-banner")).toContainText("Robinhood live account ••••5678");
    await expect(page.getByTestId("equity-comparison")).toContainText("prev close: Arc start-of-day reading");
    // Only the switch's own list of environments is read without ?env.
    expect(calls.filter((u) => u.pathname !== "/api/meta" && u.searchParams.get("env") !== "live").map(String)).toEqual([]);
    await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Trades" }).click();
    await expect(page).toHaveURL(/\/trades\?(.*&)?env=live/);
    await page.getByTestId("live-back").click();
    await expect(page).toHaveURL(/\/trades$/);
    await expect(page.getByTestId("live-banner")).toHaveCount(0);
  });

  test("the banner is on every page, and a fresh load is paper", async ({ page }) => {
    for (const p of PAGES) {
      await open(page, `${p}?env=live`);
      await expect(page.getByTestId("live-banner"), p).toBeVisible();
      await expect(page.getByTestId("env-switch"), p).toHaveAttribute("data-env", "live");
    }
    await open(page, "/");
    await expect(page.getByTestId("env-switch")).toHaveAttribute("data-env", "paper");
  });
});

test("no live store: the switch is off and a live link says why", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(page, "/");
  await expect(page.getByTestId("env-switch").getByRole("button", { name: "LIVE" })).toBeDisabled();
  await open(page, "/?env=live");
  await expect(page.getByTestId("live-banner")).toContainText("no live store yet");
  await page.getByTestId("live-back").click();
  await expect(page.getByTestId("live-banner")).toHaveCount(0);
});

const SHOTS = [
  { name: "desktop", width: 1440, height: 900, tag: [] as string[] },
  { name: "mobile", width: 390, height: 844, tag: [] as string[] },
  { ...PHONE_75, tag: [PHONE_75_TAG] },
] as const;
for (const vp of SHOTS)
  for (const theme of ["dark", "light"] as const)
    test.describe(`environment shell ${vp.name} ${theme}`, { tag: [...vp.tag] }, () => {
      test.use({ baseURL: LIVE_URL, viewport: { width: vp.width, height: vp.height } });
      test("both environments", async ({ page }) => {
        for (const env of ["paper", "live"] as const) {
          await open(page, `/?env=${env}`, theme);
          await expect(page.getByTestId("overview")).toBeVisible();
          await expect(page.getByTestId("env-switch")).toHaveAttribute("data-env", env);
          await expectNoOverflow(page);
          if (vp.name !== "desktop") await expectTouchTargets(page, "header");
          await page.screenshot({ path: `e2e/screenshots/env-${env}-${vp.name}-${theme}.png` });
        }
      });
    });
