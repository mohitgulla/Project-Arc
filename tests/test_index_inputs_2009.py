"""E33.4: 2010-2019 inputs: event days as known at the time, the second input set, the checks."""

from __future__ import annotations

import datetime as dt
import json
import shutil
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest
from pydantic import ValidationError

from arc.data.history.store import ParquetHistoryStore
from arc.research.closes import UnderlyingStore, write_index_closes
from arc.research.data import (
    VALIDATION_INPUTS,
    VALIDATION_START,
    IndexData,
    StudyRefusedError,
)
from arc.research.entry import decide_entries
from arc.research.event_days import CALENDARS, EventDays, load_event_days
from arc.research.input_check import differences, rule_weeks, year_table
from arc.utils.calendar import ET, is_session, sessions_between
from arc.utils.yamlload import safe_load
from scripts import index_inputs_2009 as script
from tests.backtest_data_fixtures import synth_rows, write_history
from tests.test_index_entry import _rules
from tests.test_index_study import DAY, _spec, _write

if TYPE_CHECKING:
    from pathlib import Path

D = dt.date
EVENTS = load_event_days()
ENTRY = D(2013, 10, 14)  # a Monday in the government shutdown


# --- event days ----------------------------------------------------------------


@pytest.mark.parametrize("year", range(2009, 2020))
def test_every_year_has_8_fed_decisions_and_12_cpi_releases(year: int) -> None:
    fed = [d for d in EVENTS.fomc if d.year == year]
    cpi = [d for d in EVENTS.cpi if d.year == year]
    assert (len(fed), len(cpi)) == (8, 12)
    assert all(is_session(d) and d.weekday() in (1, 2, 3) for d in fed)
    assert {d.month for d in cpi} == set(range(1, 13))
    # BLS published on Good Friday 2017.
    assert [d for d in cpi if not is_session(d)] == ([D(2017, 4, 14)] if year == 2017 else [])


def test_the_shutdown_dates_change_only_when_announced() -> None:
    def ahead(day: dt.date) -> list[dt.date]:
        return [d for d in EVENTS.known("cpi", day) if d >= day][:2]

    assert ahead(D(2013, 10, 14)) == [D(2013, 10, 16), D(2013, 11, 15)]
    assert ahead(D(2013, 10, 17)) == [D(2013, 11, 15), D(2013, 12, 17)]  # the day it was announced
    assert ahead(D(2013, 10, 18)) == [D(2013, 10, 30), D(2013, 11, 15)]
    assert ahead(D(2013, 10, 31)) == [D(2013, 11, 20), D(2013, 12, 17)]
    assert EVENTS.known("fomc", ENTRY) == EVENTS.fomc


def test_no_rule_ever_sees_an_unscheduled_fed_decision() -> None:
    days = {u.date for u in EVENTS.fomc_unscheduled}
    assert len(days) == 10
    for u in EVENTS.fomc_unscheduled:
        for day in (u.date, u.date - dt.timedelta(days=1), D(2023, 12, 29)):
            assert not days & set(EVENTS.known("fomc", day))


def test_2020_to_2023_events_did_not_change() -> None:
    before = safe_load(CALENDARS[1].read_text())
    for day in sessions_between(D(2020, 1, 1), D(2023, 12, 31)):
        assert [d for d in EVENTS.known("fomc", day) if d >= day] == [
            d for d in before["fomc"] if d >= day
        ]
        assert [d for d in EVENTS.known("cpi", day) if d >= day] == [
            d for d in before["cpi"] if d >= day
        ]


def test_an_entry_in_the_last_week_of_2019_sees_january() -> None:
    day = D(2019, 12, 30)
    assert min(d for d in EVENTS.known("cpi", day) if d >= day) == D(2020, 1, 14)
    assert min(d for d in EVENTS.known("fomc", day) if d >= day) == D(2020, 1, 29)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"cpi": [D(2013, 2, 1), D(2013, 1, 1)]}, "ascend"),
        ({"cpi": [D(2013, 1, 1), D(2013, 1, 1)]}, "ascend"),
        ({"was": D(2013, 1, 1)}, "new date only"),
        ({"now": D(2013, 1, 9)}, "new date only"),
        ({"fomc_unscheduled": [{"date": D(2013, 1, 30), "what": "x"}]}, "unscheduled"),
    ],
)
def test_a_calendar_that_contradicts_itself_is_refused(change: dict[str, Any], match: str) -> None:
    move = {"kind": "cpi", "was": D(2013, 1, 5), "now": D(2013, 1, 1), "announced": D(2013, 1, 1)}
    move |= {k: change.pop(k) for k in ("was", "now") if k in change}
    good = {"fomc": [D(2013, 1, 30)], "cpi": [D(2013, 1, 1)], "moved": [move]}
    with pytest.raises(ValidationError, match=match):
        EventDays.model_validate(good | change)


# --- the second input set ------------------------------------------------------


def _history(root: Path) -> Path:
    """Dev inputs in *root*, 2013 inputs in its sub-folder, 2013 quotes under another provider."""
    _write(root)
    days = sessions_between(D(2012, 10, 1), D(2013, 12, 31))
    closes = pd.Series([90.0 + 0.1 * (i % 2) for i in range(len(days))], index=days)
    closes[ENTRY] = 100.0
    folder = root / VALIDATION_INPUTS
    UnderlyingStore(folder).write("SPY", closes)
    shutil.copytree(root / "rates", folder / "rates")
    pd.DataFrame({"date": [D(2013, 10, 11)], "rate": [0.01]}).to_parquet(
        folder / "rates" / "treasury_3m.parquet"
    )
    cover = {"from": "2009-01-01", "to": "2023-12-31", "rows": [["2013-12-20", 0.98]]}
    (folder / "rates" / "dividends.json").write_text(json.dumps({"SPY": cover}))
    for index, v in (("SPY", 1.0), ("VIX", 20.0), ("VIX3M", 22.0)):
        write_index_closes(root, index, dict.fromkeys(days, v))
    rows = synth_rows("SPY", [ENTRY], [100.0], strikes_each_side=15)
    named = {d: [r.model_copy(update={"provider": "file"}) for r in rs] for d, rs in rows.items()}
    write_history(root, "SPY", named, provider="file")
    return root


def test_2013_entries_use_their_own_inputs_and_2023_ones_do_not(tmp_path: Path) -> None:
    root = _history(tmp_path)
    old = IndexData(root, years="validation", quotes_from="file")
    assert old.close("SPY", ENTRY) == 100.0
    assert old.rate(ENTRY) == 0.01
    assert old.dividends("SPY", ENTRY, D(2013, 12, 31)) == 0.98
    dev = IndexData(root)
    assert dev.close("SPY", ENTRY) is None
    assert dev.rate(DAY) == 0.04
    assert dev.quotes_provider() == "thetadata"
    # A published run is locked to the hash of its inputs: the new folder must not change it.
    with_folder = dev.inputs_sha256
    shutil.rmtree(root / VALIDATION_INPUTS)
    again = IndexData(root)
    again.closes("SPY")
    assert again.inputs_sha256 == with_folder


def test_all_four_rules_read_2013_inputs(tmp_path: Path) -> None:
    root = _history(tmp_path)
    spec = _spec(
        entry_rules=_rules(
            up="spy_vs_sma200_pct > 0",
            term="vix_term_slope_pct > 0",
            vol="iv_minus_rv_pts > 0",
            cpi="sessions_to_cpi > 2",
        )
    )
    data = IndexData(root, years="validation", quotes_from="file")
    got = decide_entries(data, spec, [ENTRY]).set_index("rule")
    # 100 against closes near 90, and nothing from the 1.0 in SPY's index file.
    assert got.loc["up", "spy_vs_sma200_pct"] == pytest.approx(11, abs=0.1)
    assert got.loc["term", "outcome"] == "fire"
    assert got.loc["vol", "outcome"] in ("fire", "no_fire")
    # The release did not come on the 16th, but on the 14th the schedule still said so.
    assert (got.loc["cpi", "sessions_to_cpi"], got.loc["cpi", "outcome"]) == (2, "no_fire")


def test_2010_2019_quotes_need_a_named_source(tmp_path: Path) -> None:
    root = _history(tmp_path)
    with pytest.raises(StudyRefusedError, match="name the option history"):
        IndexData(root, years="validation").raw_day("SPY", ENTRY)
    # A source without that day is not an error: the volatility rule reads "unknown".
    data = IndexData(root, years="validation", quotes_from="none")
    spec = _spec(entry_rules=_rules(vol="iv_minus_rv_pts > 0"))
    assert decide_entries(data, spec, [ENTRY])["outcome"].tolist() == ["unknown"]
    assert not ParquetHistoryStore(root).path_for("none", "SPY", ENTRY).exists()


# --- the checks ----------------------------------------------------------------


def test_differences_lists_the_worst_first_and_ignores_a_cent() -> None:
    days = sessions_between(D(2013, 1, 2), D(2013, 1, 8))
    new = pd.Series([10.0, 10.01, 10.0, 7.0], index=days[:4])
    old = pd.Series([10.0, 10.0, 10.5, 10.0, 1.0], index=days)
    n, far = differences(new, old, over=0.01)
    assert n == 4
    assert list(far.index) == [days[3], days[2]]
    assert far["gap"].tolist() == [-3.0, -0.5]


def test_year_table_counts_every_missing_input(tmp_path: Path) -> None:
    root = _history(tmp_path)
    days = sessions_between(D(2012, 10, 1), D(2013, 12, 31))
    write_index_closes(root, "VIX3M", dict.fromkeys(days[5:], 22.0))
    data = IndexData(root, years="validation", quotes_from="none")
    t = year_table(data, EVENTS, D(2012, 10, 1), D(2013, 12, 31))
    assert t["sessions"].tolist() == [62, 252]
    assert t["no_spy"].tolist() == [0, 0]
    assert t["no_vix3m"].tolist() == [5, 0]
    assert t["no_rate"].tolist() == [62, 251]  # one T-bill quote, on 2013-10-11
    # It serves 2013-10-11 to 10-21, seven sessions.
    assert t["old_rate"].tolist() == [62, 252 - 7]
    assert t["no_sma200"].tolist() == [62, 199 - 62]
    assert t["dividends"].tolist() == [0, 1]
    assert t[["fed", "fed_unscheduled", "cpi"]].to_numpy().tolist() == [[8, 0, 12], [8, 1, 12]]


def test_rule_weeks_counts_fires_and_unknowns() -> None:
    days = [D(2012, 12, 31), D(2013, 1, 7), D(2013, 1, 14)]
    got = pd.DataFrame(
        [
            (day, rule, outcome)
            for day, pair in zip(
                days, (("fire", "fire"), ("fire", "unknown"), ("no_fire", "no_fire")), strict=True
            )
            for rule, outcome in zip(("one", "all"), pair, strict=True)
        ],
        columns=["entry_date", "rule", "outcome"],
    )
    t = rule_weeks(got, all_rules="all")
    assert t.to_dict("index") == {
        2012: {"weeks": 1, "unknown": 0, "one": 1, "all": 1},
        2013: {"weeks": 2, "unknown": 1, "one": 1, "all": 0},
    }


# --- fetching ------------------------------------------------------------------


def _yahoo(days: list[dt.date], paid: list[dt.date], **events: object) -> bytes:
    def stamp(d: dt.date) -> int:
        return int(dt.datetime.combine(d, dt.time(9, 30), ET).timestamp())

    result = {
        "timestamp": [stamp(d) for d in days],
        "indicators": {
            "quote": [{"close": [92.95999908447266] * len(days)}],
            "adjclose": [{"adjclose": [67.0] * len(days)}],
        },
        "events": {
            "dividends": {str(i): {"date": stamp(d), "amount": 0.5} for i, d in enumerate(paid)},
            **events,
        },
    }
    return json.dumps({"chart": {"result": [result]}}).encode()


def _full() -> tuple[list[dt.date], list[dt.date]]:
    days = sessions_between(script.START, D(2024, 1, 5))
    paid = [
        next(d for d in days if d >= D(y, m, 15)) for y in range(2009, 2024) for m in (3, 6, 9, 12)
    ]
    return days, paid


RATES = """observation_date,DTB3
2009-01-02,0.08
2009-01-19,.
2011-09-22,0.00
2015-10-01,-0.02
2023-12-29,5.20
"""


def test_yahoo_closes_are_raw_and_end_before_2024() -> None:
    days, paid = _full()
    closes, dividends = script.parse_yahoo(_yahoo(days, [*paid, D(2024, 1, 3)]))
    assert closes.iloc[0] == 92.96  # not adjclose, and without the 32-bit noise
    assert (closes.index[0], closes.index[-1]) == (D(2009, 1, 2), D(2023, 12, 29))
    assert dividends[-1][0] == paid[-1].isoformat()
    with pytest.raises(ValueError, match="split"):
        script.parse_yahoo(_yahoo(days, paid, splits={"1": {"date": 1}}))


def test_zero_and_negative_t_bill_rates_are_kept() -> None:
    got = script.parse_rates(RATES).set_index("date")["rate"]
    assert len(got) == 4
    assert got[D(2011, 9, 22)] == 0.0
    assert got[D(2015, 10, 1)] < 0


def test_incomplete_inputs_are_named() -> None:
    days, paid = _full()
    rates = script.parse_rates(RATES)
    closes, dividends = script.parse_yahoo(_yahoo(days, paid))
    assert script.problems(closes, dividends, rates) == ""
    assert "1 sessions missing" in script.problems(closes.drop(days[9]), dividends, rates)
    assert "four dividends" in script.problems(closes, dividends[1:], rates)
    assert "T-bill" in script.problems(closes, dividends, rates.iloc[:-1])


def test_fetch_writes_what_a_study_reads_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days, paid = _full()
    answers = {"yahoo": _yahoo(days, paid), "fred": RATES.encode()}
    monkeypatch.setattr(script, "_get", lambda url: answers["yahoo" if "yahoo" in url else "fred"])
    now = dt.datetime(2026, 12, 28, 19, 0, tzinfo=ET)
    assert script.fetch(tmp_path, replace=False, now=now) == 0
    data = IndexData(tmp_path, years="validation", quotes_from="none")
    assert data.close("SPY", VALIDATION_START + dt.timedelta(days=3)) == 92.96
    assert len(data.ex_dates("SPY")) == 60
    path = tmp_path / VALIDATION_INPUTS / "underlying_daily" / "SPY.parquet"
    before = path.read_bytes()
    assert script.fetch(tmp_path, replace=False, now=now) == 1
    answers["yahoo"] = _yahoo(days[1:], paid)
    assert script.fetch(tmp_path, replace=True, now=now) == 1  # incomplete: the old files stay
    assert path.read_bytes() == before
