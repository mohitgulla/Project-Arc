/**
 * E15.7 (D69): which account the Tower is viewing, shared by every page and API hook.
 *
 * The URL is the source of truth (`?arm=XP-12:t1`; shareable). In-app links don't carry the
 * parameter, so the provider remembers the arm chosen in this page load and puts it back on
 * the URL after an in-app navigation drops it. Nothing is persisted: a fresh load without
 * `?arm` is always Production (owner). `?arm=control` is an explicit Production.
 *
 * E29.5a (D142): the environment (`?env=live`) is part of the same view and follows the same
 * rules, so a fresh load is always paper.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { NavigationType, useLocation, useNavigate, useNavigationType } from "react-router-dom";

import { namesView, parseView, searchWithView, type View } from "./env";

interface ArmState {
  /** `?arm=` value under view; `null` = Production. */
  arm: string | null;
  /** Switch to *arm* (`null` = back to Production), keeping the page and its other params. */
  setArm: (arm: string | null) => void;
  /** What every API call is scoped to: the arm plus the environment. */
  view: View;
  /** Switch between paper (`null`) and live. Arms belong to one store, so the arm is dropped. */
  setEnv: (env: View["env"]) => void;
}

const PAPER: View = { arm: null, env: null };
const ArmContext = createContext<ArmState>({ arm: null, setArm: () => undefined, view: PAPER, setEnv: () => undefined });

export function ArmProvider({ children }: { children: ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const explicit = namesView(location.search);
  const navType = useNavigationType();
  const [kept, setKept] = useState<View>(() => parseView(location.search));
  // URL wins whenever it names the view (or on load / back-forward); an in-app link
  // without the params keeps it.
  const { arm, env } = explicit || navType === NavigationType.Pop ? parseView(location.search) : kept;

  const keptRef = useRef(kept);

  // Runs on URL changes only (not on `kept` changes, so a switch can't race its navigation).
  // Back/forward (POP) takes the URL as it is, so Back can return to Production.
  useEffect(() => {
    if (namesView(location.search) || navType === NavigationType.Pop) {
      keptRef.current = parseView(location.search);
      setKept(keptRef.current);
      return;
    }
    const k = keptRef.current;
    if (k.arm || k.env)
      navigate({ pathname: location.pathname, search: searchWithView(location.search, k), hash: location.hash }, { replace: true });
  }, [location.pathname, location.search, location.hash, navType, navigate]);

  const setView = useCallback(
    (next: View) => {
      keptRef.current = next;
      setKept(next);
      navigate({ pathname: location.pathname, search: searchWithView(location.search, next), hash: location.hash });
    },
    [navigate, location.pathname, location.search, location.hash],
  );

  const value = useMemo<ArmState>(
    () => ({
      arm,
      view: { arm, env },
      setArm: (next) => setView({ arm: next, env }),
      setEnv: (next) => setView({ arm: null, env: next }),
    }),
    [arm, env, setView],
  );
  return <ArmContext.Provider value={value}>{children}</ArmContext.Provider>;
}

/** The account under view and the switch action. */
export function useArmState(): ArmState {
  return useContext(ArmContext);
}

/** The scope every API call carries (`?arm=`, `?env=`; nothing for paper Production). */
export function useView(): View {
  return useContext(ArmContext).view;
}
