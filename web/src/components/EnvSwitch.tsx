import { useArmState } from "../lib/armContext";
import { liveBannerText, type Env } from "../lib/env";
import { useBaseMeta, useControlMeta } from "../lib/useApi";

/** The environment under view: the URL's, else the store the Tower was started on. */
export function useEnv(): Env {
  const { view } = useArmState();
  const base = useBaseMeta();
  return view.env ?? (base.data?.env === "live" ? "live" : "paper");
}

/**
 * E29.5a (D142): the paper / live switch, in the sticky header of every page. Live reads the
 * Robinhood account's store (`?env=live`) and turns the switch red, so it is also the badge that
 * stays on screen while a page scrolls. Compact (phones): one button showing the current
 * environment; a tap switches.
 */
export function EnvSwitch({ compact = false }: { compact?: boolean }) {
  const { setEnv } = useArmState();
  const env = useEnv();
  const envs = useBaseMeta().data?.envs ?? [];
  const pick = (next: Env) => {
    if (next !== env) setEnv(next === "live" ? "live" : null);
  };
  // Until the list loads (or on error) only the current environment is offered.
  const off = (e: Env) => (e === env ? undefined : (envs.find((x) => x.env === e) ?? { available: false, detail: "Loading" }));
  const reason = (e: Env) => {
    const m = off(e);
    return m && !m.available ? (m.detail ?? "Not available") : null;
  };
  const tone = (e: Env) => (e === "live" ? "bg-neg-bg text-neg-text" : "bg-range-active text-[color:var(--range-active-text)]");
  const word = (e: Env) => (e === "live" ? "LIVE" : "Paper");
  if (compact) {
    const next: Env = env === "live" ? "paper" : "live";
    const why = reason(next);
    return (
      <button
        type="button"
        data-testid="env-switch"
        data-env={env}
        disabled={why !== null}
        onClick={() => pick(next)}
        aria-label={`Environment: ${env}. Switch to ${next}`}
        title={why ?? `Switch to ${next}`}
        className="arc-press arc-touch flex shrink-0 items-center justify-center"
      >
        <span className={`rounded-pill px-2 py-0.5 text-micro font-bold ${tone(env)}`}>{word(env)}</span>
      </button>
    );
  }
  return (
    <div role="group" aria-label="Environment" data-testid="env-switch" data-env={env} className="flex shrink-0 gap-1 rounded-control bg-control p-1">
      {(["paper", "live"] as const).map((e) => {
        const on = e === env;
        const why = reason(e);
        return (
          <button
            key={e}
            type="button"
            aria-pressed={on}
            disabled={why !== null}
            title={why ?? `View the ${e} account`}
            onClick={() => pick(e)}
            className={`arc-press min-h-[24px] rounded-pill px-2.5 text-micro disabled:cursor-not-allowed disabled:opacity-50 max-tablet:min-h-[44px] ${
              on ? `font-bold ${tone(e)}` : "text-secondary enabled:hover:bg-hover"
            }`}
          >
            {word(e)}
          </button>
        );
      })}
    </div>
  );
}

/** Red banner on every page while live is under view, with the masked account and the way back. */
export function LiveBanner() {
  const { view, setEnv } = useArmState();
  const env = useEnv();
  const base = useBaseMeta();
  const meta = useControlMeta();
  if (env !== "live") return null;
  const live = base.data?.envs?.find((x) => x.env === "live");
  const missing = live && !live.available ? (live.detail ?? "not available") : null;
  return (
    <div
      role="status"
      data-testid="live-banner"
      className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-neg bg-neg-bg px-4 py-2 text-caption text-neg-text tablet:px-6"
    >
      <span className="rounded-pill border border-neg px-2 py-0.5 text-micro font-bold">LIVE</span>
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
        {missing ? `Nothing to show: ${missing}` : liveBannerText(meta.data?.account)}
      </span>
      {view.env === "live" && (
        <button
          type="button"
          onClick={() => setEnv(null)}
          data-testid="live-back"
          className="arc-press arc-touch -my-2 inline-flex items-center justify-center rounded-control px-2 font-semibold hover:bg-hover tablet:min-h-0"
        >
          Back to Paper
        </button>
      )}
    </div>
  );
}
