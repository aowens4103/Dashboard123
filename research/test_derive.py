"""Tests for the derived-series calculations.

Synthetic data only: P123 and FRED are unreachable from the build
environment. The P123 reply shape is taken from p123api 2.1.0's own parsing
code, so these prove the counting is right for that shape, not that a live
reply matches it. `derive.py --benchmark` is the live check.

Run: python3 research/test_derive.py
"""

from __future__ import annotations

import datetime as dt
import math
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent / "series"))

import derive
import store
from sources import SourceError
from store import Observation

BOND = {30, 50, 55, 60}


def _isolate(tmp: pathlib.Path):
    store.DATA_DIR = tmp
    store.MANIFEST_PATH = tmp / "_manifest.json"


def _days(values, start=dt.date(2026, 9, 1)):
    return [Observation((start + dt.timedelta(days=i)).isoformat(), v)
            for i, v in enumerate(values)]


def _block(date, highs, lows, sectors):
    n = len(highs)
    return {"dt": date, "p123Uids": list(range(n)),
            "tickers": [f"T{i}" for i in range(n)], "data": [highs, lows, sectors]}


# --- rolling correlation ----------------------------------------------------

def test_corr_perfect_positive_and_negative():
    a = _days([float(i) for i in range(30)])
    up = _days([2.0 * i + 1 for i in range(30)])
    down = _days([-3.0 * i for i in range(30)])
    pos = derive.rolling_corr(a, up, 21)
    neg = derive.rolling_corr(a, down, 21)
    assert len(pos) == 10 and all(abs(o.value - 1) < 1e-9 for o in pos), pos
    assert all(abs(o.value + 1) < 1e-9 for o in neg), neg


def test_corr_matches_textbook_value():
    xs = [1.0, 2.0, 3.0, 4.0, 5.0]
    ys = [2.0, 1.0, 4.0, 3.0, 5.0]
    out = derive.rolling_corr(_days(xs), _days(ys), 5)
    assert len(out) == 1 and abs(out[0].value - 0.8) < 1e-9, out


def test_corr_pairs_only_shared_dates():
    a = _days([float(i) for i in range(25)])
    # b is missing every fifth date (a holiday on one calendar only)
    b = [o for i, o in enumerate(_days([float(i) for i in range(25)])) if i % 5]
    out = derive.rolling_corr(a, b, 21)
    assert not out, "only 20 shared dates, so no 21-point window"
    out = derive.rolling_corr(a, b, 15)
    assert out and out[-1].date == a[-1].date


def test_corr_flat_input_writes_nothing():
    out = derive.rolling_corr(_days([1.0] * 30), _days([float(i) for i in range(30)]), 21)
    assert out == [], "a flat series has no correlation; must not be 0 or NaN"


def test_corr_on_changes_differs_from_levels():
    a = _days([float(i) + (1 if i % 2 else 0) for i in range(30)])
    b = _days([float(i) for i in range(30)])
    lv = derive.rolling_corr(a, b, 21)[-1].value
    ch = derive.rolling_corr(a, b, 21, on="changes")
    assert lv > 0.9, lv
    assert ch == [], "b's changes are flat, so changes-correlation is undefined"


def test_corr_rejects_window_straddling_a_gap():
    a = _days([float(i) for i in range(10)]) + _days([float(i) for i in range(10, 21)],
                                                     start=dt.date(2026, 12, 1))
    out = derive.rolling_corr(a, a, 21, max_span_days=45)
    assert out == [], out
    assert derive.rolling_corr(a, a, 21), "without the guard it would compute"


def test_derive_corr_end_to_end_through_store():
    with tempfile.TemporaryDirectory() as td:
        _isolate(pathlib.Path(td))
        store.write_series("wti_front", _days([70 + i for i in range(30)]),
                           source="fixture", method="t")
        store.write_series("us10y", _days([4 + i / 100 for i in range(30)]),
                           source="fixture", method="t")
        ok, detail = derive.derive_corr(derive.load_catalog())
        assert ok, detail
        got = store.read_series("wti_us10y_corr_1m")
        assert len(got) == 10 and abs(got[-1].value - 1) < 1e-9
        assert "rolling_corr" in store.read_manifest()["wti_us10y_corr_1m"]["source"]


def test_derive_corr_without_inputs_fails_and_writes_nothing():
    with tempfile.TemporaryDirectory() as td:
        _isolate(pathlib.Path(td))
        ok, detail = derive.derive_corr(derive.load_catalog())
        assert not ok and "ingest.py" in detail
        assert not store.read_series("wti_us10y_corr_1m")


# --- breadth ----------------------------------------------------------------

def test_breadth_counts_and_nonbond_share():
    # 10 members: 2 highs; 4 lows of which sectors 55 (bond), 45, 45, 20
    highs = [1, 1, 0, 0, 0, 0, 0, 0, 0, 0]
    lows = [0, 0, 1, 1, 1, 1, 0, 0, 0, 0]
    sect = [45, 10, 55, 45, 45, 20, 30, 30, 55, 60]
    payload = {"dates": [_block("2026-09-21", highs, lows, sect)]}
    out, notes = derive.breadth_from_payload(payload, BOND)
    assert out["spx_new_highs"] == [Observation("2026-09-21", 2.0)]
    assert out["spx_new_lows"] == [Observation("2026-09-21", 4.0)]
    assert out["new_low_nonbond_share"] == [Observation("2026-09-21", 0.75)]
    assert not notes, notes


def test_breadth_single_date_reply_shape():
    payload = {"cost": 1, "quotaRemaining": 99,
               **_block("2026-09-21", [1, 0], [0, 1], [45, 45])}
    out, _ = derive.breadth_from_payload(payload, BOND)
    assert out["spx_new_lows"][0].value == 1.0


def test_breadth_zero_lows_gives_no_share_not_zero():
    payload = {"dates": [_block("2026-09-21", [1, 0, 0], [0, 0, 0], [45, 45, 45])]}
    out, notes = derive.breadth_from_payload(payload, BOND)
    assert out["spx_new_lows"][0].value == 0.0
    assert out["new_low_nonbond_share"] == []
    assert any("no new lows" in n for n in notes)


def test_breadth_patchy_coverage_skips_date():
    n = 100
    highs = [None] * 10 + [0] * 90   # 90% coverage, below the 95% floor
    payload = {"dates": [_block("2026-09-21", highs, [0] * n, [45] * n),
                         _block("2026-09-22", [0] * n, [1] + [0] * 99, [45] * n)]}
    out, notes = derive.breadth_from_payload(payload, BOND)
    assert [o.date for o in out["spx_new_lows"]] == ["2026-09-22"]
    assert any("2026-09-21" in x and "skipped" in x for x in notes)


def test_breadth_nan_counts_as_missing_not_false():
    n = 20
    highs = [math.nan] * 2 + [0] * 18
    payload = {"dates": [_block("2026-09-21", highs, [0] * n, [45] * n)]}
    out, notes = derive.breadth_from_payload(payload, BOND)
    assert out["spx_new_highs"] == [], "90% coverage must skip, NaN is not 'no high'"


def test_breadth_missing_sector_on_a_low_skips_share():
    payload = {"dates": [_block("2026-09-21", [0, 0], [1, 1], [45, None])]}
    out, notes = derive.breadth_from_payload(payload, BOND)
    assert out["spx_new_lows"][0].value == 2.0
    assert out["new_low_nonbond_share"] == []


def test_breadth_unknown_shape_raises():
    try:
        derive.breadth_from_payload({"rows": []}, BOND)
    except SourceError as exc:
        assert "--dump" in str(exc)
    else:
        raise AssertionError("an unknown reply must fail loudly")


def test_breadth_params_follow_catalog():
    cat = derive.load_catalog()
    p = derive.breadth_params(cat, ["2026-09-21"])
    assert p["formulas"] == [cat["spx_new_highs"]["derivation"]["formula"],
                             cat["spx_new_lows"]["derivation"]["formula"],
                             cat["new_low_nonbond_share"]["derivation"]["group_by"]]
    assert p["asOfDts"] == ["2026-09-21"] and p["universe"] == "SP500"


def test_derive_breadth_merges_and_records_provenance():
    with tempfile.TemporaryDirectory() as td:
        _isolate(pathlib.Path(td))
        store.write_series("spx_new_lows", [Observation("2026-09-18", 12.0),
                                            Observation("2026-09-21", 99.0)],
                           source="old", method="old")
        payload = {"cost": 2, "quotaRemaining": 500,
                   "dates": [_block("2026-09-21", [1, 0, 0], [0, 1, 1], [45, 55, 20])]}
        orig = derive.fetch_p123
        derive.fetch_p123 = lambda params: payload
        try:
            res = derive.derive_breadth(derive.load_catalog(), ["2026-09-21"])
        finally:
            derive.fetch_p123 = orig
        assert all(ok for _, ok, _ in res), res
        lows = store.read_series("spx_new_lows")
        assert lows == [Observation("2026-09-18", 12.0), Observation("2026-09-21", 2.0)]
        assert store.read_series("new_low_nonbond_share")[0].value == 0.5
        assert store.read_manifest()["spx_new_lows"]["source"].startswith("p123:")


def test_derive_breadth_without_keys_writes_nothing():
    import os
    with tempfile.TemporaryDirectory() as td:
        _isolate(pathlib.Path(td))
        saved = {k: os.environ.pop(k, None) for k in ("P123_API_ID", "P123_API_KEY")}
        try:
            res = derive.derive_breadth(derive.load_catalog(), ["2026-09-21"])
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        assert res and not any(ok for _, ok, _ in res)
        assert not store.read_series("spx_new_lows")


# --- dates ------------------------------------------------------------------

def test_last_complete_weekday_skips_today_and_weekend():
    assert derive.last_complete_weekday(dt.date(2026, 11, 30)) == dt.date(2026, 11, 27)  # Mon -> Fri
    assert derive.last_complete_weekday(dt.date(2026, 11, 27)) == dt.date(2026, 11, 26)


def test_pending_dates_incremental_from_last_stored():
    with tempfile.TemporaryDirectory() as td:
        _isolate(pathlib.Path(td))
        store.write_series("spx_new_lows", [Observation("2026-11-20", 5.0)],
                           source="t", method="t")
        got = derive.pending_dates(dt.date(2026, 11, 27), None)
        assert got == ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"], got
        assert len(derive.pending_dates(dt.date(2026, 11, 27), 10)) == 10


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = []
    for name, fn in tests:
        try:
            fn()
            print(f"  pass  {name}")
        except AssertionError as exc:
            failed.append(name)
            print(f"  FAIL  {name}: {exc}")
        except Exception as exc:
            failed.append(name)
            print(f"  ERROR {name}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - len(failed)}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
