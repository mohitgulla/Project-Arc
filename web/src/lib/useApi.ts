import { useQuery } from "@tanstack/react-query";

import { apiGet, type ApiPath, type Meta, type Positions, type Snapshot } from "./api";
import type { BacktestDetail, BacktestsList } from "./backtests";
import type { ExperimentDetail, ExperimentsList } from "./experiments";
import type { MlModelDetailResponse, MlModels, MlStudies, MlStudyDetail } from "./ml";
import type { ContextEntry, RunDetail } from "./ops";
import type { Overview, OverviewRange } from "./overview";
import type { Funnel, Performance } from "./performance";
import { useView } from "./armContext";
import { keepWithinEnv, withView, type View } from "./env";
import { useSettings } from "./settings";
import {
  apiQuery,
  type SearchResponse,
  type TradeDetail,
  type TradeFilterOptions,
  type TradeList,
  type TradeQuery,
} from "./trades";

/**
 * Polling queries (TOWER_DESIGN §7): refetch at the Settings interval (30/60/120 s),
 * paused while the tab is hidden (refetchIntervalInBackground=false) and refreshed on
 * focus. No websockets.
 */
function usePoll() {
  const { refreshS } = useSettings();
  return {
    refetchInterval: refreshS * 1000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  } as const;
}

export function useMeta() {
  return useMetaOf(useView());
}

/**
 * E15.7: Production's `/api/meta` (no `?arm`) of the environment under view, for the arm
 * switcher's list. `arms` always come from control, and this still loads when the URL names an
 * arm the API refuses (404). Shares the cache entry with `useMeta()` on Production.
 */
export function useControlMeta() {
  const { env } = useView();
  return useMetaOf({ arm: null, env });
}

/** E29.5a: the Tower's own `/api/meta`, which lists the environments (loads when live 404s). */
export function useBaseMeta() {
  return useMetaOf({ arm: null, env: null });
}

function useMetaOf(view: View) {
  const poll = usePoll();
  return useQuery<Meta>({
    queryKey: [view, "meta"],
    queryFn: ({ signal }) => apiGet("/api/meta", { query: withView(undefined, view), signal }),
    ...poll,
  });
}

export function useSnapshot() {
  const view = useView();
  const poll = usePoll();
  return useQuery<Snapshot>({
    queryKey: [view, "snapshot"],
    queryFn: ({ signal }) => apiGet("/api/snapshot", { query: withView(undefined, view), signal }),
    ...poll,
  });
}

export function useOverview(range: OverviewRange) {
  const view = useView();
  const poll = usePoll();
  return useQuery<Overview>({
    queryKey: [view, "overview", range],
    queryFn: ({ signal }) => apiGet("/api/overview", { query: withView({ range }, view), signal }),
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

export function useTrades(q: TradeQuery) {
  const view = useView();
  const poll = usePoll();
  return useQuery<TradeList>({
    queryKey: [view, "trades", apiQuery(q)],
    queryFn: ({ signal }) => apiGet("/api/trades", { query: withView(apiQuery(q), view), signal }),
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

export function useTradeFilters() {
  const view = useView();
  return useQuery<TradeFilterOptions>({
    queryKey: [view, "trade-filters"],
    queryFn: ({ signal }) => apiGet("/api/trades/filters", { query: withView(undefined, view), signal }),
    staleTime: 60_000,
  });
}

export function useTrade(hash: string | undefined) {
  const view = useView();
  const poll = usePoll();
  return useQuery<TradeDetail>({
    queryKey: [view, "trade", hash],
    // The path template is typed; the hash is URL-safe hex.
    queryFn: ({ signal }) =>
      apiGet(`/api/trades/${hash}` as "/api/trades/{proposal_hash}", {
        query: withView(undefined, view),
        signal,
      }),
    enabled: Boolean(hash),
    ...poll,
  });
}

export function useSearch(q: string) {
  const view = useView();
  return useQuery<SearchResponse>({
    queryKey: [view, "search", q],
    queryFn: ({ signal }) => apiGet("/api/search", { query: withView({ q }, view), signal }),
    enabled: q.trim().length > 0,
    staleTime: 30_000,
    placeholderData: keepWithinEnv(view),
  });
}

export function usePositions(status: "open" | "closed" | "all") {
  const view = useView();
  const poll = usePoll();
  return useQuery<Positions>({
    queryKey: [view, "positions", status],
    queryFn: ({ signal }) => apiGet("/api/positions", { query: withView({ status }, view), signal }),
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

/** Performance (E8.7c): the server caches each response for 60 s per DB state. */
/** E13.14 (D56): the idea funnel for ET days [from, to] (the Performance page's period). */
export function useFunnel(period: { first: string; last: string } | undefined) {
  const view = useView();
  const poll = usePoll();
  return useQuery<Funnel>({
    queryKey: [view, "funnel", period?.first, period?.last],
    queryFn: ({ signal }) =>
      apiGet("/api/performance/funnel", { query: withView({ from: period?.first, to: period?.last }, view), signal }),
    enabled: !!period,
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

export function usePerformance(q: Record<string, string>) {
  const view = useView();
  const poll = usePoll();
  return useQuery<Performance>({
    queryKey: [view, "performance", q],
    queryFn: ({ signal }) => apiGet("/api/performance", { query: withView(q, view), signal }),
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

type OpsPath = Extract<
  ApiPath,
  | "/api/ops/session"
  | "/api/ops/health"
  | "/api/ops/alerts"
  | "/api/ops/halts"
  | "/api/ops/runs"
  | "/api/ops/budget"
  | "/api/ops/context"
  | "/api/ops/sources"
  | "/api/ops/llm"
  | "/api/ops/config"
  | "/api/ops/universe"
>;

/** Ops & pipeline (E8.7d): one polled query per card. */
export function useOps<P extends OpsPath>(path: P, query?: Record<string, string | number>) {
  const view = useView();
  const poll = usePoll();
  return useQuery({
    queryKey: [view, "ops", path, query ?? {}],
    queryFn: ({ signal }) => apiGet(path, { query: withView(query, view), signal }),
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

export function useRun(runId: string | undefined) {
  const view = useView();
  const poll = usePoll();
  return useQuery<RunDetail>({
    queryKey: [view, "ops-run", runId],
    queryFn: ({ signal }) =>
      apiGet(`/api/ops/runs/${runId}` as "/api/ops/runs/{run_id}", { query: withView(undefined, view), signal }),
    enabled: Boolean(runId),
    ...poll,
  });
}

/** Experiments (E10.5): the latest stored evaluation per experiment. */
export function useExperiments() {
  const view = useView();
  const poll = usePoll();
  return useQuery<ExperimentsList>({
    queryKey: [view, "experiments"],
    queryFn: ({ signal }) => apiGet("/api/experiments", { query: withView(undefined, view), signal }),
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

/** D124: backtest studies on the Experiments page (research ledger, Production-level). */
export function useBacktests() {
  const view = useView();
  const poll = usePoll();
  return useQuery<BacktestsList>({
    queryKey: [view, "backtests"],
    queryFn: ({ signal }) => apiGet("/api/backtests", { query: withView(undefined, view), signal }),
    placeholderData: keepWithinEnv(view),
    ...poll,
  });
}

export function useBacktest(id: string | undefined) {
  const view = useView();
  const poll = usePoll();
  return useQuery<BacktestDetail>({
    queryKey: [view, "backtest", id],
    queryFn: ({ signal }) =>
      apiGet(`/api/backtests/${id}` as "/api/backtests/{study_id}", { query: withView(undefined, view), signal }),
    enabled: Boolean(id),
    ...poll,
  });
}

export function useExperiment(id: string | undefined) {
  const view = useView();
  const poll = usePoll();
  return useQuery<ExperimentDetail>({
    queryKey: [view, "experiment", id],
    queryFn: ({ signal }) =>
      apiGet(`/api/experiments/${id}` as "/api/experiments/{experiment_id}", { query: withView(undefined, view), signal }),
    enabled: Boolean(id),
    ...poll,
  });
}

/** Model registry + ML studies (Model tab): read from the stored eval files, Production-level. */
export function useMlModels(enabled = true) {
  const view = useView();
  const poll = usePoll();
  return useQuery<MlModels>({
    queryKey: [view, "ml-models"],
    queryFn: ({ signal }) => apiGet("/api/ml/models", { query: withView(undefined, view), signal }) as Promise<MlModels>,
    placeholderData: keepWithinEnv(view),
    enabled,
    ...poll,
  });
}

export function useMlModel(family: string | undefined, version: string | undefined) {
  const view = useView();
  const poll = usePoll();
  return useQuery<MlModelDetailResponse>({
    queryKey: [view, "ml-model", family, version],
    queryFn: ({ signal }) =>
      apiGet(`/api/ml/models/${encodeURIComponent(family ?? "")}/${encodeURIComponent(version ?? "")}` as "/api/ml/models/{family}/{version}", {
        query: withView(undefined, view),
        signal,
      }) as Promise<MlModelDetailResponse>,
    enabled: Boolean(family && version),
    ...poll,
  });
}

export function useMlStudies(enabled = true) {
  const view = useView();
  const poll = usePoll();
  return useQuery<MlStudies>({
    queryKey: [view, "ml-studies"],
    queryFn: ({ signal }) => apiGet("/api/ml/studies", { query: withView(undefined, view), signal }) as Promise<MlStudies>,
    placeholderData: keepWithinEnv(view),
    enabled,
    ...poll,
  });
}

export function useMlStudy(id: string | undefined) {
  const view = useView();
  const poll = usePoll();
  return useQuery<MlStudyDetail>({
    queryKey: [view, "ml-study", id],
    queryFn: ({ signal }) => apiGet(`/api/ml/studies/${id}` as "/api/ml/studies/{study_id}", { query: withView(undefined, view), signal }) as Promise<MlStudyDetail>,
    enabled: Boolean(id),
    ...poll,
  });
}

export function useContextEntry(id: string | undefined) {
  const view = useView();
  return useQuery<ContextEntry>({
    queryKey: [view, "ops-context", id],
    queryFn: ({ signal }) =>
      apiGet(`/api/ops/context/${id}` as "/api/ops/context/{entry_id}", { query: withView(undefined, view), signal }),
    enabled: Boolean(id),
    staleTime: 60_000,
  });
}
