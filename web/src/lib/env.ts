/**
 * E29.5a (D142): which environment's store the Tower reads: paper (the default) or live (the
 * Robinhood account). Like `?arm=`, the choice lives in the URL only (`?env=live`), so a link is
 * shareable and a fresh load is always paper.
 */
import type { Schemas } from "./api";
import { ARM_PARAM, parseArm, withArm } from "./arm";

export type Env = "paper" | "live";
export type EnvMeta = Schemas["EnvMeta"];

/** What every API call is scoped to. `env: null` = the Tower's own store (paper). */
export interface View {
  arm: string | null;
  env: "live" | null;
}

export const ENV_PARAM = "env";

/** The view a location search string names. */
export function parseView(search: string): View {
  return { arm: parseArm(search), env: new URLSearchParams(search).get(ENV_PARAM)?.trim() === "live" ? "live" : null };
}

/** Whether *search* names a view itself (else an in-app link keeps the current one). */
export function namesView(search: string): boolean {
  const p = new URLSearchParams(search);
  return p.has(ARM_PARAM) || p.has(ENV_PARAM);
}

/** *search* with the view's parameters set (or removed at their defaults); others are kept. */
export function searchWithView(search: string, view: View): string {
  const p = new URLSearchParams(search);
  if (view.arm) p.set(ARM_PARAM, view.arm);
  else p.delete(ARM_PARAM);
  if (view.env) p.set(ENV_PARAM, view.env);
  else p.delete(ENV_PARAM);
  const s = p.toString();
  return s ? `?${s}` : "";
}

/** Adds `arm` / `env` to an API query object (nothing for paper Production). */
export function withView<Q extends Record<string, string | number | undefined>>(
  query: Q | undefined,
  view: View,
): Q & { arm?: string; env?: "live" } {
  const q = withArm(query, view.arm);
  return view.env ? { ...q, env: view.env } : q;
}

/**
 * `placeholderData` that keeps the previous result while a new one loads, but never across
 * environments: paper numbers must not show under the LIVE banner (or the reverse).
 * Every query key starts with its {@link View}.
 */
export function keepWithinEnv(view: View) {
  return <T>(prev: T | undefined, prevQuery?: { queryKey: readonly unknown[] }): T | undefined => {
    const was = prevQuery?.queryKey[0] as View | undefined;
    return was && was.env === view.env ? prev : undefined;
  };
}

/** Live banner text; *account* is already masked by the API (`••••1234`). */
export function liveBannerText(account: string | null | undefined): string {
  return account ? `Robinhood live account ${account}` : "Robinhood live account";
}
