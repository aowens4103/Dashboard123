"""Compute the four derived series the trip-wires depend on.

    spx_new_highs           count of S&P 500 members at a new 52-week high
    spx_new_lows            count of S&P 500 members at a new 52-week low
    new_low_nonbond_share   share of the new-low list outside the bond proxies
    wti_us10y_corr_1m       rolling correlation, WTI to the 10-year yield

The first three come from ONE Portfolio123 `data_universe` call per run (the
P123 API allows one request at a time per key, shared with the dashboard).
The correlation needs no network at all: it reads `wti_front` and `us10y`,
which `ingest.py` already pulls from FRED.

Run, after `ingest.py`:
    python3 research/series/derive.py                  # all four, incremental
    python3 research/series/derive.py wti_us10y_corr_1m
    python3 research/series/derive.py --backfill 260   # ~a year of breadth
    python3 research/series/derive.py --benchmark      # check vs 2026-09-21
    python3 research/series/derive.py --sectors        # pin bond-proxy codes
    python3 research/series/derive.py --dump raw.json  # save the P123 reply

Same rule as the auto feeds: a calculation that cannot be trusted writes
nothing. A date with patchy P123 coverage is skipped, never filled.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import yaml

from sources import SourceError
from store import Observation, read_series, write_series

CATALOG_PATH = pathlib.Path(__file__).parent / "catalog.yaml"
BREADTH_SERIES = ("spx_new_highs", "spx_new_lows", "new_low_nonbond_share")
CORR_SERIES = ("wti_us10y_corr_1m",)

# A date counts only if this share of universe members returned a value for
# the high and low formulas. Below it, a count would undercount silently.
MIN_COVERAGE = 0.95

# Default incremental window when nothing is stored yet, in weekdays.
DEFAULT_BACKFILL = 30


def load_catalog() -> dict:
    with open(CATALOG_PATH) as fh:
        return yaml.safe_load(fh) or {}


# ---------------------------------------------------------------------------
# Rolling correlation (pure; FRED inputs come from the store)
# ---------------------------------------------------------------------------

def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None  # a flat input has no correlation; do not invent one
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


def rolling_corr(a: list[Observation], b: list[Observation], window: int, *,
                 on: str = "levels", max_span_days: int | None = None
                 ) -> list[Observation]:
    """Rolling Pearson correlation over `window` dates where BOTH have a value.

    Dates are inner-joined, so a holiday in one series (FRED's WTI and
    Treasury calendars differ) drops that date rather than pairing mismatched
    days. `on="changes"` correlates daily first differences instead of levels.
    `max_span_days` rejects a window that straddles a data gap: 21 paired
    points spread over three months is not a one-month correlation.
    """
    if on not in ("levels", "changes"):
        raise ValueError(f"on must be 'levels' or 'changes', not {on!r}")
    bmap = {o.date: o.value for o in b}
    paired = [(o.date, o.value, bmap[o.date]) for o in sorted(a, key=lambda o: o.date)
              if o.date in bmap]
    if on == "changes":
        paired = [(paired[i][0], paired[i][1] - paired[i - 1][1],
                   paired[i][2] - paired[i - 1][2]) for i in range(1, len(paired))]

    out: list[Observation] = []
    for end in range(window - 1, len(paired)):
        chunk = paired[end - window + 1:end + 1]
        if max_span_days is not None:
            span = (dt.date.fromisoformat(chunk[-1][0])
                    - dt.date.fromisoformat(chunk[0][0])).days
            if span > max_span_days:
                continue
        r = _pearson([c[1] for c in chunk], [c[2] for c in chunk])
        if r is not None:
            out.append(Observation(chunk[-1][0], round(r, 6)))
    return out


def derive_corr(catalog: dict) -> tuple[bool, str]:
    spec = catalog["wti_us10y_corr_1m"]["derivation"]
    a_name, b_name = spec["inputs"]
    window = int(spec["window_days"])
    on = spec.get("on", "levels")
    max_span = spec.get("max_span_days")
    a, b = read_series(a_name), read_series(b_name)
    if not a or not b:
        missing = [n for n, s in ((a_name, a), (b_name, b)) if not s]
        return False, (f"input not ingested: {', '.join(missing)}. "
                       f"Run ingest.py first (needs FRED_API_KEY).")
    obs = rolling_corr(a, b, window, on=on, max_span_days=max_span)
    if not obs:
        return False, f"fewer than {window} paired dates in {a_name}/{b_name}"
    entry = write_series(
        "wti_us10y_corr_1m", obs,
        source=f"derived:rolling_corr({a_name},{b_name})",
        method=f"pearson on {on}, {window} paired obs, derive.py",
    )
    return True, f"{entry['rows']} rows, latest {entry['last_date']} = {obs[-1].value:.3f}"


# ---------------------------------------------------------------------------
# Breadth from a P123 data_universe response (pure parsing and counting)
# ---------------------------------------------------------------------------

def _truthy(v) -> bool | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f):
        return None
    return f > 0.5  # P123 boolean formulas evaluate to 1 / 0


def _blocks(payload: dict) -> list[dict]:
    """The per-date blocks of a data_universe reply.

    Shape taken from p123api 2.1.0's own to_pandas code: multi-date requests
    return {"dates": [{"dt", "p123Uids", "tickers", "data": [[f1...], ...]}]};
    a single asOfDt returns those keys at the top level.
    """
    if isinstance(payload.get("dates"), list):
        return payload["dates"]
    if "data" in payload and "dt" in payload:
        return [payload]
    raise SourceError("P123 data_universe: unrecognised reply shape, top-level keys "
                      f"{sorted(payload)}. Re-run with --dump and share the file.")


def breadth_from_payload(payload: dict, bond_sectors: set[int], *,
                         min_coverage: float = MIN_COVERAGE
                         ) -> tuple[dict[str, list[Observation]], list[str]]:
    """Counts per date. Formulas must be requested as [high, low, sector].

    Returns ({series: observations}, [skip notes]). A date whose high/low
    coverage is below `min_coverage` is skipped for all three series. The
    non-bond share is skipped on a date with zero new lows (0/0 is unknown,
    not zero) or where any new-low member lacks a sector code.
    """
    out: dict[str, list[Observation]] = {s: [] for s in BREADTH_SERIES}
    notes: list[str] = []
    for block in _blocks(payload):
        date = str(block.get("dt", ""))[:10]
        data = block.get("data") or []
        if len(data) < 3:
            notes.append(f"{date}: expected 3 formula columns, got {len(data)}")
            continue
        highs_raw, lows_raw, sectors_raw = data[0], data[1], data[2]
        n = len(highs_raw)
        if n == 0:
            notes.append(f"{date}: empty universe")
            continue
        highs = [_truthy(v) for v in highs_raw]
        lows = [_truthy(v) for v in lows_raw]
        cov = min(sum(h is not None for h in highs), sum(l is not None for l in lows)) / n
        if cov < min_coverage:
            notes.append(f"{date}: only {cov:.0%} of {n} members returned values; skipped")
            continue
        n_high = sum(1 for h in highs if h)
        n_low = sum(1 for l in lows if l)
        out["spx_new_highs"].append(Observation(date, float(n_high)))
        out["spx_new_lows"].append(Observation(date, float(n_low)))

        if n_low == 0:
            notes.append(f"{date}: no new lows, so no non-bond share")
            continue
        low_sectors = [sectors_raw[i] for i, l in enumerate(lows) if l]
        codes = []
        for s in low_sectors:
            try:
                codes.append(int(float(s)))
            except (TypeError, ValueError):
                codes = None
                break
        if codes is None:
            notes.append(f"{date}: a new-low member has no sector code; share skipped")
            continue
        nonbond = sum(1 for c in codes if c not in bond_sectors)
        out["new_low_nonbond_share"].append(Observation(date, round(nonbond / n_low, 6)))
    return out, notes


def sector_census(payload: dict) -> dict[int, list[str]]:
    """Sector code -> tickers, from the most recent date in the reply."""
    block = _blocks(payload)[-1]
    tickers = block.get("tickers") or []
    sectors = (block.get("data") or [[], [], []])[2]
    census: dict[int, list[str]] = {}
    for t, s in zip(tickers, sectors):
        try:
            census.setdefault(int(float(s)), []).append(t)
        except (TypeError, ValueError):
            census.setdefault(-1, []).append(t)
    return census


# ---------------------------------------------------------------------------
# P123 call (the only networked part)
# ---------------------------------------------------------------------------

def weekdays(end: dt.date, n: int) -> list[str]:
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= dt.timedelta(days=1)
    return sorted(out)


def last_complete_weekday(today: dt.date) -> dt.date:
    # GUESS: P123 refreshes overnight, so today's date would carry yesterday's
    # close under today's label. Ask for the last weekday before today.
    d = today - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def pending_dates(today: dt.date, backfill: int | None) -> list[str]:
    end = last_complete_weekday(today)
    if backfill:
        return weekdays(end, backfill)
    stored = read_series("spx_new_lows")
    if not stored:
        return weekdays(end, DEFAULT_BACKFILL)
    last = dt.date.fromisoformat(stored[-1].date)
    dates, d = [], last + dt.timedelta(days=1)
    while d <= end:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += dt.timedelta(days=1)
    return dates


def breadth_params(catalog: dict, dates: list[str]) -> dict:
    hi = catalog["spx_new_highs"]["derivation"]
    lo = catalog["spx_new_lows"]["derivation"]
    sh = catalog["new_low_nonbond_share"]["derivation"]
    return {
        "universe": lo.get("universe", "SP500"),
        "asOfDts": dates,
        "formulas": [hi["formula"], lo["formula"], sh["group_by"]],
        "names": ["is_high", "is_low", "sector"],
        "pitMethod": "Prelim",
        "type": "stock",
    }


def fetch_p123(params: dict) -> dict:
    api_id = os.getenv("P123_API_ID", "").strip()
    api_key = os.getenv("P123_API_KEY", "").strip()
    if not api_id or not api_key or api_id == "your_api_id_here":
        raise SourceError("P123: P123_API_ID / P123_API_KEY not set in .env")
    try:
        import p123api
    except ImportError as exc:
        raise SourceError("P123: pip install p123api (it is in the root requirements.txt)") from exc
    try:
        client = p123api.Client(api_id=api_id, api_key=api_key)
        payload = client.data_universe(params)
    except Exception as exc:
        raise SourceError(f"P123 data_universe: {type(exc).__name__}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SourceError(f"P123 data_universe: expected a JSON object, got {type(payload).__name__}")
    return payload


def _merge(name: str, new: list[Observation]) -> list[Observation]:
    fresh = {o.date for o in new}
    return [o for o in read_series(name) if o.date not in fresh] + new


def derive_breadth(catalog: dict, dates: list[str], *, dump: str | None = None
                   ) -> list[tuple[str, bool, str]]:
    if not dates:
        return [(s, True, "already up to date") for s in BREADTH_SERIES]
    params = breadth_params(catalog, dates)
    try:
        payload = fetch_p123(params)
    except SourceError as exc:
        return [(s, False, str(exc)) for s in BREADTH_SERIES]
    if dump:
        pathlib.Path(dump).write_text(json.dumps(payload, indent=1))
    cost = payload.get("cost")
    quota = payload.get("quotaRemaining")
    bond = {int(c) for c in catalog["new_low_nonbond_share"]["derivation"]["bond_proxy_sectors"]}
    try:
        series, notes = breadth_from_payload(payload, bond)
    except SourceError as exc:
        return [(s, False, str(exc)) for s in BREADTH_SERIES]
    for n in notes:
        print(f"  note  {n}")
    print(f"  P123 cost {cost}, quota remaining {quota}, {len(dates)} dates requested")

    results = []
    formulas = dict(zip(BREADTH_SERIES, params["formulas"]))
    for name in BREADTH_SERIES:
        obs = series[name]
        if not obs:
            results.append((name, False, "no usable dates in the reply"))
            continue
        method = (f"data_universe {params['universe']} count of {formulas['spx_new_lows']}"
                  f" grouped by {params['formulas'][2]} excluding sectors {sorted(bond)}"
                  if name == "new_low_nonbond_share"
                  else f"data_universe {params['universe']} count of {formulas[name]}")
        entry = write_series(name, _merge(name, obs),
                             source=f"p123:data_universe:{params['universe']}", method=method)
        results.append((name, True, f"+{len(obs)} dates, {entry['rows']} rows, "
                                    f"latest {entry['last_date']} = {obs[-1].value:g}"))
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

BENCHMARK = {"date": "2026-09-21", "spx_new_lows": 30, "spx_new_highs": 7}



def _load_dotenv() -> None:
    """Pick up keys from the repo-root .env the dashboard already uses."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(pathlib.Path(__file__).resolve().parents[2] / ".env")


def main(argv: list[str]) -> int:
    _load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("series", nargs="*", help="default: all four")
    ap.add_argument("--backfill", type=int, help="fetch the last N weekdays of breadth")
    ap.add_argument("--benchmark", action="store_true",
                    help=f"fetch {BENCHMARK['date']} only and compare to the known counts")
    ap.add_argument("--sectors", action="store_true",
                    help="print sector codes in the universe with example tickers")
    ap.add_argument("--dump", help="also save the raw P123 reply to this file")
    args = ap.parse_args(argv)
    catalog = load_catalog()

    if args.benchmark or args.sectors:
        date = BENCHMARK["date"] if args.benchmark else last_complete_weekday(dt.date.today()).isoformat()
        try:
            payload = fetch_p123(breadth_params(catalog, [date]))
        except SourceError as exc:
            print(f"FAIL  {exc}")
            return 1
        if args.dump:
            pathlib.Path(args.dump).write_text(json.dumps(payload, indent=1))
        if args.sectors:
            for code, tickers in sorted(sector_census(payload).items()):
                print(f"  {code:>6}  {len(tickers):>3}  {', '.join(sorted(tickers)[:8])}")
            print("\nPut the utilities, staples, telecom and real-estate codes in "
                  "catalog.yaml under new_low_nonbond_share.derivation.bond_proxy_sectors.")
            return 0
        series, notes = breadth_from_payload(payload, set())
        got = {k: (series[k][0].value if series[k] else None)
               for k in ("spx_new_lows", "spx_new_highs")}
        print(f"  {date}: P123 lows={got['spx_new_lows']} highs={got['spx_new_highs']}  "
              f"expected lows={BENCHMARK['spx_new_lows']} highs={BENCHMARK['spx_new_highs']}")
        for n in notes:
            print(f"  note  {n}")
        ok = (got["spx_new_lows"] == BENCHMARK["spx_new_lows"]
              and got["spx_new_highs"] == BENCHMARK["spx_new_highs"])
        print("  MATCH" if ok else "  MISMATCH: try alternate_formula in catalog.yaml")
        return 0 if ok else 1

    targets = args.series or list(BREADTH_SERIES + CORR_SERIES)
    bad = [t for t in targets if t not in BREADTH_SERIES + CORR_SERIES]
    if bad:
        print(f"not a derived series: {', '.join(bad)}")
        return 2

    results: list[tuple[str, bool, str]] = []
    if any(t in BREADTH_SERIES for t in targets):
        dates = pending_dates(dt.date.today(), args.backfill)
        results += [r for r in derive_breadth(catalog, dates, dump=args.dump)
                    if r[0] in targets]
    if "wti_us10y_corr_1m" in targets:
        ok, detail = derive_corr(catalog)
        results.append(("wti_us10y_corr_1m", ok, detail))

    for name, ok, detail in results:
        print(f"  {'ok  ' if ok else 'FAIL'}  {name:24} {detail}")
    failures = sum(1 for _, ok, _ in results if not ok)
    print(f"\n{len(results) - failures}/{len(results)} derived")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
