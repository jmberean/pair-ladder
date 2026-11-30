"""BRTI proxy: methodology v17.0 rules on small hand-checked books."""

import numpy as np
import pytest

from index.brti import (
    BrtiParams,
    BrtiProxy,
    clean_book,
    index_from_books,
    order_size_cap,
    pv_curve,
    uncross,
    winsorize_sorted,
)
from index.exchanges import PARSERS

P = BrtiParams()


def sym_book(name, mid, t=100.0, n=60, step=1.0, size=1.0):
    bids = [(mid - step * (i + 0.5), size) for i in range(n)]
    asks = [(mid + step * (i + 0.5), size) for i in range(n)]
    return clean_book(name, t, bids, asks)


def test_clean_book_sorts_drops_bad_entries_and_rejects_crossed():
    b = clean_book("x", 0, [(99, 1), (100, 2), (98, 0), (-1, 5)], [(102, 1), (101, 3)])
    assert b.bids.tolist() == [[100, 2], [99, 1]]
    assert b.asks.tolist() == [[101, 3], [102, 1]]
    assert clean_book("x", 0, [(101, 1)], [(100, 1)]) is None  # crossed
    assert clean_book("x", 0, [], [(100, 1)]) is None  # empty side


def test_uncross_removes_lesser_size_until_uncrossed():
    bids = np.array([[101.0, 2.0], [100.0, 5.0]])
    asks = np.array([[100.0, 3.0], [102.0, 1.0]])
    b, a = uncross(bids, asks)
    # 101 vs 100: remove 2 -> bid level gone, ask 100 has 1 left.
    # 100 vs 100: remove 1 -> ask 100 gone, bid 100 has 4 left. 100 < 102: stop.
    assert b.tolist() == [[100.0, 4.0]]
    assert a.tolist() == [[102.0, 1.0]]


def test_winsorize():
    s = np.arange(1.0, 11.0)
    assert winsorize_sorted(s, 1).tolist() == [2, 2, 3, 4, 5, 6, 7, 8, 9, 9]


def test_order_size_cap_equal_sizes_is_that_size():
    bids = np.array([[100.0 - i, 2.0] for i in range(60)])
    asks = np.array([[101.0 + i, 2.0] for i in range(60)])
    assert order_size_cap(bids, asks, P) == pytest.approx(2.0)


def test_order_size_cap_trims_outlier():
    sizes = [1.0] * 99 + [1000.0]
    bids = np.array([[100.0 - 0.01 * i, s] for i, s in enumerate(sizes[:50])])
    asks = np.array([[101.0 + 0.01 * i, s] for i, s in enumerate(sizes[50:])])
    # n = 100, k = 1: the 1000 is trimmed from the mean and winsorized to 1 -> sd 0.
    assert order_size_cap(bids, asks, P) == pytest.approx(1.0)


def test_pv_curve_marginal_price():
    side = np.array([[101.0, 1.0], [102.0, 2.0], [103.0, 1.0]])
    v = np.array([0.5, 1.0, 1.5, 3.0, 4.0, 4.5])
    out = pv_curve(side, v)
    assert out[:5].tolist() == [101.0, 101.0, 102.0, 102.0, 103.0]
    assert np.isnan(out[5])


def test_symmetric_book_gives_its_mid():
    raw, diag = index_from_books([sym_book("a", 50_000.0), sym_book("b", 50_000.0)], P)
    assert raw == pytest.approx(50_000.0)
    assert diag["utilized_depth"] > 0 and diag["spacing"] > 0


def test_index_between_exchange_mids():
    raw, _ = index_from_books([sym_book("a", 50_000.0), sym_book("b", 50_010.0)], P)
    assert 50_000.0 < raw < 50_010.0


def test_stale_and_erroneous_exchanges_excluded():
    px = BrtiProxy(P)
    books = {"a": sym_book("a", 50_000.0, t=100.0), "b": sym_book("b", 50_000.0, t=80.0),
             "c": None}
    r = px.compute(books, calc_time=100.5)
    assert r.used == ["a"]
    assert "stale" in r.excluded["b"] and "c" in r.excluded


def test_potentially_erroneous_hysteresis():
    px = BrtiProxy(P)

    def at(dev):
        return {"a": sym_book("a", 50_000.0), "b": sym_book("b", 50_000.0),
                "c": sym_book("c", 50_000.0 * (1 + dev))}

    assert "c" in px.compute(at(0.06), 100.0).excluded  # > 5%: flagged
    assert "c" in px.compute(at(0.03), 100.0).excluded  # still >= 2.5%: stays out
    assert "c" in px.compute(at(0.02), 100.0).used  # < 2.5%: reinstated


def test_calculation_failure_publishes_nothing():
    r = BrtiProxy(P).compute({"a": None, "b": None}, 100.0)
    assert r.value is None and r.raw is None


def test_value_rounded_to_cent():
    r = BrtiProxy(P).compute({"a": sym_book("a", 50_000.004)}, 100.0)
    assert r.value == pytest.approx(50_000.0) and r.raw == pytest.approx(50_000.004)


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("coinbase", {"bids": [["100", "1", 1]], "asks": [["101", "2", 1]]}),
        ("kraken", {"error": [], "result": {"XXBTZUSD": {"bids": [["100", "1", 0]],
                                                         "asks": [["101", "2", 0]]}}}),
        ("bitstamp", {"bids": [["100", "1"]], "asks": [["101", "2"]]}),
        ("gemini", {"bids": [{"price": "100", "amount": "1"}],
                    "asks": [{"price": "101", "amount": "2"}]}),
        ("cryptocom", {"code": 0, "result": {"data": [{"bids": [["100", "1", "1"]],
                                                       "asks": [["101", "2", "1"]]}]}}),
        ("bullish", {"bids": [{"price": "100", "priceLevelQuantity": "1"}],
                     "asks": [{"price": "101", "priceLevelQuantity": "2"}]}),
        ("lmax", {"status": "OPEN", "bids": [{"price": "100", "quantity": "1"}],
                  "asks": [{"price": "101", "quantity": "2"}]}),
    ],
)
def test_parsers(name, payload):
    assert PARSERS[name](payload) == ([(100.0, 1.0)], [(101.0, 2.0)])


def test_validate_parse_and_compare():
    import polars as pl

    from index.validate import compare, parse_rtis

    html = ('x"rtis":[{"value":"100.00","time":1000000},{"value":"100.01","time":1001000},'
            '{"value":"100.02","time":1002000}],"y"')
    r = parse_rtis(html)
    assert r["ts"].to_list() == [1000, 1001, 1002]
    proxy = pl.DataFrame({"calc_ms": [1000300, 1001300, 1002300],
                          "raw": [100.0, 100.01, 100.02], "n_used": [7, 7, 7],
                          "a_lag_ms": [300, 300, 300], "b_lag_ms": [310, 290, 400]})
    best = {s.offset_s: s for s in compare(proxy, r)}[0]
    assert best.n == 3 and best.max_abs_bp == pytest.approx(0.0, abs=1e-9)


def test_diagnose_separates_timing_noise_from_bias():
    import numpy as np
    import polars as pl

    from index.validate import diagnose

    rng = np.random.default_rng(3)
    n = 600
    brti_px = 50_000 * np.exp(np.cumsum(rng.normal(0, 0.8e-4, n)))
    ts = np.arange(1_000_000, 1_000_000 + n)
    # Proxy samples 0.4 of the way to the next print, plus a constant +0.4 bp bias.
    nxt = np.append(brti_px[1:], brti_px[-1])
    proxy_px = (0.6 * brti_px + 0.4 * nxt) * (1 + 0.4e-4)
    rtis = pl.DataFrame({"ts": ts, "brti": brti_px})
    proxy = pl.DataFrame({"calc_ms": ts * 1000 + 300, "raw": proxy_px, "n_used": 7,
                          "a_lag_ms": 300})
    d = diagnose(proxy, rtis, 0)
    assert d.corr_next_move > 0.9  # error driven by the next move
    assert d.timing_adjusted_sd_bp < 0.05  # nothing left once timing is removed
    assert abs(d.quiet_bias_bp - 0.4) < 0.1


def test_proxy_seconds_snaps_drifted_grid_stamps():
    import polars as pl

    from index.validate import proxy_seconds

    # Streaming rows from before the integer-ms clock fix drifted to ...001 and ...201.
    calc = [1_000_000, 1_000_200, 1_001_001, 1_001_201, 1_002_000, 1_002_999]
    p = pl.DataFrame({"calc_ms": calc, "raw": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
                      "n_used": [7] * 6})
    out = proxy_seconds(p)
    assert out["ts"].to_list() == [1000, 1001, 1002, 1003]
    assert out["proxy"].to_list() == [1.0, 3.0, 5.0, 6.0]
