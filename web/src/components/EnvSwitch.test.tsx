// E29.5a (D142): the paper / live switch and banner in every state, rendered from a seeded cache.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { ArmProvider } from "../lib/armContext";
import type { View } from "../lib/env";
import { SettingsProvider } from "../lib/settings";
import { EnvSwitch, LiveBanner } from "./EnvSwitch";

const PAPER: View = { arm: null, env: null };
const LIVE: View = { arm: null, env: "live" };

function render(url: string, live: { available: boolean; detail: string | null }, compact = false): string {
  const qc = new QueryClient();
  const envs = [{ env: "paper", available: true, detail: null }, { env: "live", ...live }];
  qc.setQueryData([PAPER, "meta"], { env: "paper", account: null, envs });
  if (live.available) qc.setQueryData([LIVE, "meta"], { env: "live", account: "••••5678", envs });
  return renderToStaticMarkup(
    <QueryClientProvider client={qc}>
      <SettingsProvider>
        <MemoryRouter initialEntries={[url]}>
          <ArmProvider>
            <EnvSwitch compact={compact} />
            <LiveBanner />
          </ArmProvider>
        </MemoryRouter>
      </SettingsProvider>
    </QueryClientProvider>,
  );
}

const OK = { available: true, detail: null };
const NONE = { available: false, detail: "no live store yet (arc-live.db)" };

describe("EnvSwitch + LiveBanner", () => {
  it("is paper on a fresh load, with no banner", () => {
    const html = render("/", OK);
    expect(html).toContain('data-env="paper"');
    expect(html).not.toContain("live-banner");
    expect(html).not.toContain("disabled=");
  });

  it("shows the red banner with the masked account and the way back on every live page", () => {
    for (const url of ["/?env=live", "/trades?env=live", "/ops/config?env=live"]) {
      const html = render(url, OK);
      expect(html).toContain('data-env="live"');
      expect(html).toContain("bg-neg-bg");
      expect(html).toContain("Robinhood live account ••••5678");
      expect(html).toContain("Back to Paper");
    }
  });

  it("disables LIVE without a live store, and a live link says why", () => {
    expect(render("/", NONE)).toContain("disabled=");
    const html = render("/?env=live", NONE);
    expect(html).toContain("Nothing to show: no live store yet (arc-live.db)");
    expect(html).toContain("Back to Paper");
  });

  it("is one touch-sized button on phones", () => {
    const html = render("/?env=live", OK, true);
    expect(html).toContain("arc-touch");
    expect(html).toContain('aria-label="Environment: live. Switch to paper"');
  });
});
