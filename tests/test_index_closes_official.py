"""E33.9 (D219): a study reads the official closes only when its spec says so."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pandas as pd
import pytest

from arc.costs import load_cost_model
from arc.research.closes import UnderlyingStore, write_index_closes
from arc.research.data import OFFICIAL_CLOSES, IndexData, StudyRefusedError
from arc.research.report import study_cells
from arc.research.simulate import read_index_spec, spec_doc, spec_hash
from arc.utils.calendar import sessions_between
from scripts import index_closes_official as script
from tests.research_log import run_study
from tests.test_index_study import DAY, _spec, _write

REPO = Path(__file__).resolve().parent.parent
SPECS = REPO / "config" / "index_studies"
D = dt.date


def _two_sets(root: Path) -> Path:
    """Stored closes that settle at 100, official ones that settle at 96.5."""
    _write(root)
    stored = UnderlyingStore(root).read("SPY")
    late = [(d - DAY).days >= 11 for d in stored.index]
    UnderlyingStore(root / OFFICIAL_CLOSES).write("SPY", stored.mask(late, 96.5))
    return root


def test_the_study_reads_the_closes_its_spec_names(tmp_path: Path) -> None:
    root = _two_sets(tmp_path / "d")
    before = UnderlyingStore(root).path_for("SPY").read_bytes()
    found = {}
    for closes in ("stored", "official"):
        spec = _spec(name=closes, closes=closes, dev_start=DAY, dev_end=DAY)
        run = run_study(spec, root, tmp_path / "out", cost=load_cost_model())
        trades = pd.read_parquet(run / "trades.parquet")
        found[closes] = (trades["spot_exit"].iloc[0], trades["pnl_net"].iloc[0])
        found[f"{closes} inputs"] = json.loads((run / "summary.json").read_text())["inputs_sha256"]
    assert found["stored"][0] == 100.0
    assert found["official"][0] == 96.5
    assert found["official"][1] < found["stored"][1]
    assert found["official inputs"] != found["stored inputs"]
    assert UnderlyingStore(root).path_for("SPY").read_bytes() == before


def test_the_default_input_hash_ignores_the_official_folder(tmp_path: Path) -> None:
    def used(root: Path) -> str:
        data = IndexData(root)
        data.closes("SPY")
        return data.inputs_sha256

    plain = used(_write(tmp_path / "a"))
    assert used(_two_sets(tmp_path / "b")) == plain


def test_the_price_check_reads_the_same_closes(tmp_path: Path) -> None:
    from scripts.index_study_reprice import main

    root = _two_sets(tmp_path / "d")
    spec = _spec(closes="official", dev_start=DAY, dev_end=DAY)
    run = run_study(spec, root, tmp_path / "out", cost=load_cost_model())
    assert main([str(run), "--data-dir", str(root)]) == 0
    summary = run / "summary.json"
    doc = json.loads(summary.read_text())
    doc["spec"]["closes"] = "stored"
    summary.write_text(json.dumps(doc))
    assert main([str(run), "--data-dir", str(root)]) == 1


def test_official_closes_are_missing_or_not_for_these_years(tmp_path: Path) -> None:
    root = _write(tmp_path)
    with pytest.raises(FileNotFoundError, match="closes_official"):
        IndexData(root, closes_from="official").closes("SPY")
    for years in ("validation", "holdout"):
        with pytest.raises(StudyRefusedError, match="2020-2023"):
            IndexData(root, years=years, closes_from="official")  # type: ignore[arg-type]


def test_the_recheck_is_the_published_trade() -> None:
    old = read_index_spec(SPECS / "entry-rules.yaml")
    new = read_index_spec(SPECS / "entry-rules-closes.yaml")
    assert (old.closes, new.closes) == ("stored", "official")
    # The published spec keeps its hash, and the recheck counts no new version.
    assert "closes" not in spec_doc(old)
    assert spec_hash(old).startswith("d6acfd91d857")
    published = dict(study_cells(old, old.dev_start, old.dev_end))
    cells = study_cells(new, new.dev_start, new.dev_end)
    assert len(cells) == 2
    assert all(published[cell] == version for cell, version in cells)
    same = ("block_months", "seed", "ci", "fills", "min_trades", "max_loss_cap")
    assert [getattr(new, k) for k in same] == [getattr(old, k) for k in same]


# --- the script ----------------------------------------------------------------


def _auction(day: str, *prints: tuple[str, str, float]) -> dict[str, object]:
    closing = [
        {"t": f"{day}T20:00:{i:02d}Z", "x": x, "c": c, "p": p} for i, (x, c, p) in enumerate(prints)
    ]
    return {"d": day, "c": closing or None}


def test_the_official_close_is_the_listing_exchange_s() -> None:
    prints = script.closing_prints(
        [
            _auction("2020-03-12", ("P", "6", 248.11), ("T", "6", 255.24)),
            _auction("2021-06-07", ("P", "6", 422.19), ("P", "M", 422.20), ("T", "M", 422.26)),
            _auction("2021-06-08"),
        ]
    )
    got = {D(2020, 3, 12): 248.11, D(2021, 6, 7): 422.20}
    assert script.official_closes(prints, "SPY").to_dict() == got
    assert script.official_closes(prints, "QQQ").to_dict() == {
        D(2020, 3, 12): 255.24,
        D(2021, 6, 7): 422.26,
    }


def test_last_price_skips_trades_that_cannot_set_it() -> None:
    def trade(price: float, *conditions: str) -> dict[str, object]:
        return {"p": price, "c": list(conditions)}

    regular = [trade(10.0, "@"), trade(11.0, " ", "6", "X"), trade(12.0, " ", "T")]
    assert script.last_price(regular) == 11.0
    assert script.last_price([*regular, trade(13.0, " ", "I"), trade(9.0, " ", "M")]) == 11.0
    # The corrected close of the listing exchange does set it.
    assert script.last_price([*regular, trade(10.5, " ", "9")]) == 10.5
    assert script.last_price([trade(1.0, "U")]) is None


def test_a_missing_session_stops_the_fetch() -> None:
    days = sessions_between(script.START, script.END)
    assert script.problems(pd.Series(1.0, index=days)) == ""
    assert script.problems(pd.Series(1.0, index=days[1:])) == "1 sessions missing, 0 extra"


def test_check_counts_the_wrong_days(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    monkeypatch.setattr(script, "out", lines.append)
    days = [D(2020, 3, 11), D(2020, 3, 12), D(2020, 3, 13)]
    folder = tmp_path / OFFICIAL_CLOSES
    (folder / "auctions").mkdir(parents=True)
    prints = script.closing_prints(
        [
            _auction("2020-03-11", ("P", "6", 10.0)),
            _auction("2020-03-12", ("P", "6", 11.0), ("T", "6", 15.0)),
            _auction("2020-03-13", ("P", "6", 12.0)),
        ]
    )
    for t in script.LISTED_ON:
        UnderlyingStore(tmp_path).write(t, pd.Series([10.0, 15.0, 12.5], index=days))
        UnderlyingStore(folder).write(t, pd.Series([10.0, 11.0, 12.0], index=days))
        prints.to_parquet(folder / "auctions" / f"{t}.parquet", index=False)
    write_index_closes(tmp_path, "SPY", {D(2020, 3, 10): 9.0})
    assert script.stored_closes(tmp_path, "SPY").index[0] == D(2020, 3, 10)
    assert script.check(tmp_path) == 0
    shown = "".join(lines)
    assert "SPY: new closes against the official close: 3 days, 0 differ" in shown
    assert "SPY: new against stored: 3 days, 2 differ by more than a cent; on 1 of them" in shown
