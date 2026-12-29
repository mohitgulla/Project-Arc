"""E33.3: the free SPY option file is cut at 2024 before anything else, and judged on quotes."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from arc.data.history.base import OptionRight, occ_symbol
from arc.data.history.store import SCHEMA, ParquetHistoryStore
from arc.research import history_check as hc
from arc.research import spy_file
from arc.research.data import HOLDOUT_START, RateCurve, StudyRefusedError
from arc.utils.calendar import ET, sessions_between
from tests.backtest_data_fixtures import synth_rows, write_history

REPO = Path(__file__).resolve().parent.parent
LIMITS = REPO / "config" / "data_checks" / "spy-history.yaml"
NOW = dt.datetime(2026, 12, 28, 20, 0, tzinfo=ET)
RATES = RateCurve(0.04)


def _options(dates: list[dt.date | None], **cols: object) -> pd.DataFrame:
    n = len(dates)
    base: dict[str, object] = {
        "contract_id": "SPY240119P00400000",
        "symbol": "SPY",
        "expiration": pd.Timestamp("2024-01-19"),
        "strike": 400.0,
        "type": "put",
        "last": 1.0,
        "bid": 1.0,
        "ask": 1.1,
        "bid_size": 5,
        "ask_size": 6,
        "volume": 7,
        "open_interest": 8,
    }
    df = pd.DataFrame({k: [v] * n for k, v in {**base, **cols}.items()})
    df["date"] = pd.to_datetime(pd.Series(dates))
    return df


def _parquet(df: pd.DataFrame, *, group: int = 2, stats: bool = True) -> bytes:
    buf = io.BytesIO()
    table = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(table, buf, row_group_size=group, write_statistics=stats)
    return buf.getvalue()


# --- the 2024 cut ----------------------------------------------------------


@pytest.mark.parametrize("stats", [True, False])
def test_every_row_from_2024_on_is_dropped(stats: bool) -> None:
    d = dt.date
    dates = [d(2023, 12, 28), d(2023, 12, 29), d(2023, 12, 29), d(2024, 1, 2), d(2024, 1, 3)]
    # Out of order on purpose: the cut may not rely on the file being sorted.
    raw = _parquet(
        _options([*dates, d(2025, 6, 2), d(2024, 1, 1), d(2023, 1, 3), None]), stats=stats
    )
    table, dropped = spy_file.rows_before_holdout(raw)
    assert table.column("date").to_pylist() == [*dates[:3], d(2023, 1, 3)]
    assert dropped == 5


def test_a_row_group_of_locked_rows_is_not_even_decoded(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[int] = []
    real = pq.ParquetFile.read_row_group

    def spy(self: pq.ParquetFile, i: int, *a: object, **k: object) -> pa.Table:
        read.append(i)
        return real(self, i, *a, **k)

    monkeypatch.setattr(pq.ParquetFile, "read_row_group", spy)
    days = [dt.date(2023, 12, 28), dt.date(2023, 12, 29), dt.date(2024, 1, 2), dt.date(2024, 1, 3)]
    spy_file.rows_before_holdout(_parquet(_options(days)))
    assert read == [0]


def test_a_file_of_locked_rows_only_is_refused() -> None:
    with pytest.raises(ValueError, match="no row before the holdout"):
        spy_file.rows_before_holdout(_parquet(_options([dt.date(2024, 1, 2)])))
    with pytest.raises(ValueError, match="no 'date' column"):
        spy_file.rows_before_holdout(_parquet(pd.DataFrame({"x": [1]})))


def _downloads() -> dict[str, bytes]:
    days = [dt.date(2023, 12, 28), dt.date(2023, 12, 29), dt.date(2024, 1, 2)]
    underlying = pd.DataFrame(
        {
            "date": [f"{x}" for x in days],
            "close": [476.69, 475.31, 472.65],
            "adjusted_close": [470.0, 469.0, 466.0],
            "dividend_amount": 0.0,
            "split_coefficient": 1.0,
        }
    )
    return {
        "SPY_options.parquet": _parquet(_options(list(days))),
        "SPY_underlying.parquet": _parquet(underlying),
    }


def test_nothing_from_2024_reaches_the_disk(tmp_path: Path) -> None:
    files = _downloads()
    got = spy_file.fetch(
        tmp_path,
        now=NOW,
        download=lambda url: files[url.rsplit("/", 1)[1]],
        sha256={k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
    )
    assert [g["rows_dropped"] for g in got.values()] == [1, 1]
    spy_file.load(tmp_path)
    written = sorted(tmp_path.rglob("*.parquet"))
    assert len(written) == 4  # two cut files, two sessions
    for path in written:
        assert max(pq.read_table(path).column("date").to_pylist()) < HOLDOUT_START
    assert not list(tmp_path.rglob("*.tmp"))
    closes = spy_file.read_closes(tmp_path)
    assert list(closes["close"]) == [476.69, 475.31]
    # Adjusted for dividends paid after 2023, so it would carry later data back.
    assert (
        "adjusted_close"
        not in pq.read_schema(spy_file.cut_path(tmp_path, "SPY_underlying.parquet")).names
    )


def test_a_changed_download_is_refused(tmp_path: Path) -> None:
    files = _downloads()
    with pytest.raises(ValueError, match="hash"):
        spy_file.fetch(
            tmp_path, now=NOW, download=lambda _: b"other", sha256=dict.fromkeys(files, "0" * 64)
        )
    assert not list(tmp_path.rglob("*"))


def test_loading_refuses_a_cut_file_with_locked_rows(tmp_path: Path) -> None:
    path = spy_file.cut_path(tmp_path, "SPY_options.parquet")
    path.parent.mkdir(parents=True)
    pq.write_table(
        pa.table({"date": pa.array([dt.date(2023, 12, 29), HOLDOUT_START], pa.date32())}), path
    )
    with pytest.raises(ValueError, match="locked"):
        spy_file.load(tmp_path)


# --- the loader ------------------------------------------------------------


def test_rows_become_the_study_format() -> None:
    day = dt.date(2012, 1, 3)
    saturday = pd.Timestamp("2012-02-18")
    df = _options([day] * 5, expiration=saturday, contract_id="SPY120218P00120500", strike=120.5)
    df.loc[1, ["type", "contract_id"]] = ["call", "SPY120218C00120500"]
    df.loc[2, "strike"] = 0.0
    df.loc[3, "expiration"] = pd.Timestamp("2011-12-16")
    rows, n = spy_file.to_quote_rows(df)
    friday = dt.date(2012, 2, 17)  # its last session: the Saturday expiry never traded
    assert list(rows.columns) == SCHEMA.names
    assert list(rows["expiration"]) == [friday, friday]
    assert list(rows["symbol"]) == [
        occ_symbol("SPY", friday, r, 120.5) for r in (OptionRight.PUT, OptionRight.CALL)
    ]
    assert list(rows["bid"]) == [1.0, 1.0]
    assert rows["open_interest"].isna().all()  # the source does not say which day it is from
    assert rows["close"].isna().all()
    assert n == {
        "rows": 5,
        "bad_strike_or_expiry": 1,
        "expired_before_quote": 1,
        "duplicates": 1,
        "other_symbol": 0,
        "moved_expiry": 3,
    }


def test_an_expiry_on_a_holiday_moves_to_the_session_before() -> None:
    got = spy_file.last_sessions(pd.Series(pd.to_datetime(["2014-04-18", "2014-04-25"])))
    assert list(got) == [dt.date(2014, 4, 17), dt.date(2014, 4, 25)]  # April 18 was Good Friday


# --- building the trade ----------------------------------------------------

START, END = dt.date(2023, 3, 1), dt.date(2023, 4, 28)


def _source(root: Path, provider: str = "thetadata", spot: float = 100.0, **kw: object):  # noqa: ANN202
    days = sessions_between(START, END)
    # Falling, so that the puts still have a price the session before they expire.
    spots = [spot - 0.5 * i for i in range(len(days))]
    args: dict[str, object] = {"strikes_each_side": 25, "step": 1.0, "spread_frac": 0.01, **kw}
    rows = synth_rows("SPY", days, spots, provider=provider, **args)  # type: ignore[arg-type]
    write_history(root, "SPY", rows, provider=provider)
    return hc.QuoteSource(root, provider, pd.Series(spots, index=days), RATES)


def _edit(source: hc.QuoteSource, day: dt.date, change: object) -> None:
    path = source.store.path_for(source.provider, "SPY", day)
    df = pd.read_parquet(path)
    pa_table = pa.Table.from_pandas(change(df), schema=SCHEMA, preserve_index=False)  # type: ignore[operator]
    pq.write_table(pa_table, path)


def df_in(symbol: str):  # noqa: ANN202
    """1.0 on the row of *symbol*, 0.0 elsewhere."""
    return lambda df: (df["symbol"] == symbol).astype(float)


MONDAY = dt.date(2023, 3, 6)


def test_width_follows_the_price_and_is_at_least_a_dollar(tmp_path: Path) -> None:
    src = _source(tmp_path)
    w = hc.week_trade(src.day(MONDAY), MONDAY, 0.012)
    assert w.status == "ok"
    assert w.target == pytest.approx(0.012 * float(src.close("SPY", MONDAY) or 0))
    assert w.width == 1.0
    assert abs(abs(w.short_delta or 0) - 0.16) < 0.03
    assert hc.week_trade(src.day(MONDAY), MONDAY, 0.007).target == 1.0
    assert hc.week_trade(src.day(MONDAY), MONDAY, 0.028).width == 3.0


def test_width_too_far_from_the_target_is_not_built(tmp_path: Path) -> None:
    src = _source(tmp_path, step=2.5)
    w = hc.week_trade(src.day(MONDAY), MONDAY, 0.012)
    assert (w.status, w.width) == ("width_not_listed", 2.5)
    assert hc.week_trade(src.day(MONDAY), MONDAY, 0.025).status == "ok"


def test_each_reason_for_no_trade(tmp_path: Path) -> None:
    src = _source(tmp_path)
    ok = hc.week_trade(src.day(MONDAY), MONDAY, 0.012)
    assert hc.week_trade(None, MONDAY, 0.012).status == "no_option_data"

    def status(change: object) -> str:
        _edit(src, MONDAY, change)
        return hc.week_trade(src.day(MONDAY), MONDAY, 0.012).status

    raw = src.raw_day("SPY", MONDAY)
    long = raw["symbol"] == (ok.symbols or ("", ""))[1]
    is_put = raw["right"] == "put"
    assert status(lambda _: raw.assign(ask=raw["ask"].mask(long, 9.0))) == "leg_not_quoted"
    wide = raw.assign(
        bid=raw["bid"].mask(is_put, raw["bid"] * 0.86),
        ask=raw["ask"].mask(is_put, raw["ask"] * 1.14),
    )
    assert status(lambda _: wide) == "no_credit_after_cost"
    lowest = raw[~is_put | (raw["strike"] >= (ok.short or 0))]
    assert status(lambda _: lowest) == "width_not_listed"
    assert status(lambda _: raw[~is_put | (raw["strike"] >= 100)]) == "no_16_delta_put"
    assert status(lambda _: raw[is_put]) == "no_forward"
    near = pd.to_datetime(raw["expiration"]) < pd.Timestamp(MONDAY + dt.timedelta(days=20))
    assert status(lambda _: raw[near]) == "no_expiry"


def test_quotes_from_2024_on_are_refused(tmp_path: Path) -> None:
    src = hc.QuoteSource(tmp_path, "thetadata", pd.Series(dtype=float), RATES)
    with pytest.raises(StudyRefusedError, match="locked"):
        src.raw_day("SPY", HOLDOUT_START)


# --- the comparison --------------------------------------------------------


def _closes(src: hc.QuoteSource) -> pd.DataFrame:
    return pd.DataFrame({"close": src.closes, "dividend_amount": 0.0, "split_coefficient": 1.0})


def test_identical_quotes_match_on_every_figure(tmp_path: Path) -> None:
    ours, file = _source(tmp_path), _source(tmp_path, "lambdaclass")
    got = hc.compare(ours, file, _closes(file), START, END)
    assert got["weeks"] == 8
    assert got["our_weeks_with_trade"] >= 6
    limits = hc.read_limits(LIMITS)
    assert all(c["ok"] for c in hc._checks("t", limits.compare, got))
    for k in ("credit_bias", "credit_diff", "exit_diff", "spread_bias", "leg_mid_diff_pct"):
        assert got[k] == 0
    assert got["same_short_strike"] == got["exit_quotes_found"] == 1.0


def test_wrong_quotes_expiries_and_strikes_are_seen(tmp_path: Path) -> None:
    ours, file = _source(tmp_path), _source(tmp_path, "lambdaclass")
    days = sessions_between(START, END)

    def wrong(df: pd.DataFrame) -> pd.DataFrame:
        far = pd.to_datetime(df["expiration"]) - pd.to_datetime(df["date"])
        out = df[(df["strike"] % 2 == 0) | (far > pd.Timedelta(days=33))].copy()
        out["ask"] += 0.10  # wider and dearer
        return out

    for d in days[1:]:
        _edit(file, d, wrong)
    file.store.path_for("lambdaclass", "SPY", days[0]).unlink()
    closes = _closes(file)
    closes.iloc[3, 0] += 0.05
    closes.iloc[4, 2] = 2.0
    got = hc.compare(ours, file, closes, START, END)
    assert got["sessions_found"] == pytest.approx(1 - 1 / len(days))
    assert got["close_match"] == pytest.approx(1 - 1 / len(days))
    assert got["splits"] == 1
    assert 0.1 < got["missing_strikes"] < 0.9
    assert got["extra_strikes"] == 0
    assert got["legs_found"] < 1
    assert got["zone_mid_bias_pct"] > 0
    swapped = hc.compare(file, ours, closes, START, END)
    assert swapped["extra_strikes"] > 0.1


# --- one year of the file --------------------------------------------------


def test_year_counts_faults_and_unusable_weeks(tmp_path: Path) -> None:
    src = _source(tmp_path)
    days = sessions_between(START, END)
    clean = hc._year(src, 2023)
    assert clean["sessions"] == pytest.approx(len(days) / 250)
    assert clean["usable"] == 8
    assert (clean["two_sided"], clean["price_order_errors"]) == (1.0, 0.0)
    assert (clean["parity_sessions"], clean["repeated_sessions"]) == (1.0, 0.0)
    # The last three trades close after the synthetic quotes end.
    assert (clean["exits_found"], clean["exits"]) == (5, 8)
    assert "no_option_data" in clean["reasons"]
    assert clean["usable_any_expiry"] == 8
    assert clean["no_expiry_16_44_days"] == 0

    a, b, c, d = days[3:7]
    zone = hc._zone(src.day(d), hc._near(src.day(d))[0])["symbol"].tolist()  # type: ignore[arg-type]
    _edit(src, b, lambda _: src.raw_day("SPY", a).assign(date=b))  # yesterday's quotes again
    _edit(src, c, lambda df: df.assign(bid=df["bid"].mask(df["right"] == "put", 0.0)))
    dear, dead = df_in(zone[1]), df_in(zone[3])
    _edit(src, d, lambda df: df.assign(bid=df["bid"] + dear(df), ask=df["ask"] + dear(df)))
    _edit(src, d, lambda df: df.assign(bid=df["bid"].mask(dead(df) > 0, 0.0)))
    bad = hc._year(src, 2023)
    assert bad["repeated_sessions"] == pytest.approx(1 / len(days))
    assert bad["parity_sessions"] == pytest.approx(1 - 1 / len(days))
    assert 0 < bad["price_order_errors"] < 0.02
    assert 0.98 < bad["two_sided"] < 1.0


def test_another_expiry_can_rescue_a_week(tmp_path: Path) -> None:
    src = _source(tmp_path)
    first = hc.week_trade(src.day(MONDAY), MONDAY, 0.012)
    later, short = MONDAY + dt.timedelta(days=36), first.short or 0.0

    def add(df: pd.DataFrame) -> pd.DataFrame:
        near = df["expiration"] == first.expiration
        moved = df[near].assign(expiration=later)
        moved["symbol"] = moved["symbol"].str.replace("230331", f"{later:%y%m%d}")
        gap = df["strike"].between(short - 4, short - 1)
        return pd.concat([df[~near | ~gap], moved])

    _edit(src, MONDAY, add)
    assert hc.week_trade(src.day(MONDAY), MONDAY, 0.012).status == "width_not_listed"
    assert hc.week_trade(src.day(MONDAY), MONDAY, 0.012, later).status == "ok"
    assert hc._any_expiry(src.day(MONDAY), MONDAY)
    assert not hc._any_expiry(None, MONDAY)


# --- the verdict -----------------------------------------------------------


def _good() -> tuple[hc.Limits, dict[str, float], pd.DataFrame]:
    limits = hc.read_limits(LIMITS)
    compared = {k.split("_", 1)[1]: v for k, v in limits.compare.model_dump().items()}
    compared["spread_bias"] = 0.0
    year = {k.split("_", 1)[1]: v for k, v in limits.each_year.model_dump().items()}
    counts = {"usable": 50, "weeks": 52, "exits": 50, "exits_found": 50}
    return (
        limits,
        compared,
        pd.DataFrame([{"year": y, **year, **counts} for y in range(2008, 2020)]),
    )


def test_accepted_only_when_every_limit_holds() -> None:
    limits, compared, years = _good()
    assert hc.verdict(limits, compared, years)["ok"].all()

    def failed(got: dict[str, float], y: pd.DataFrame = years) -> list[tuple[str, str]]:
        v = hc.verdict(limits, got, y)
        return [(w, c) for w, c, ok in zip(v["where"], v["check"], v["ok"], strict=True) if not ok]

    assert failed({**compared, "credit_bias": -0.021}) == [("2020-2023", "max_credit_bias")]
    assert failed({**compared, "spread_bias": -0.021}) == [("2020-2023", "min_spread_bias")]
    assert failed({**compared, "spread_bias": 0.03}) == []
    assert failed({**compared, "legs_found": float("nan")}) == [("2020-2023", "min_legs_found")]

    early = years.copy()
    early.loc[early["year"] == 2008, "sessions"] = 0.5  # reported, not judged
    assert failed(compared, early) == []
    early.loc[early["year"] == 2011, "two_sided"] = 0.9
    assert failed(compared, early) == [("2011", "min_two_sided")]
    thin = years.assign(usable=48, exits_found=48)
    assert [c for _, c in failed(compared, thin)] == ["min_usable_weeks", "min_exit_quotes"]
    with pytest.raises(ValueError, match="every year"):
        hc.verdict(limits, compared, years[years["year"] != 2015])


def test_the_store_reads_the_loaded_provider(tmp_path: Path) -> None:
    _source(tmp_path, spy_file.FILE_PROVIDER)
    assert ParquetHistoryStore(tmp_path).providers() == [spy_file.FILE_PROVIDER]
