import polars as pl
import pytest

from census.fills import split_maker_records, up_terms
from recorder.store import TRADE_SCHEMA


def rec(tx, wallet, outcome, side, price, size, ts=100, ws=0):
    return {"transaction_hash": tx, "proxy_wallet": wallet, "token_id": outcome,
            "outcome": outcome, "outcome_index": 0 if outcome == "Up" else 1, "side": side,
            "price": price, "size": size, "timestamp": ts, "window_start": ws}


def df(rows):
    return pl.DataFrame(rows, schema=TRADE_SCHEMA)


@pytest.mark.parametrize(
    ("outcome", "side", "price", "p_up", "q_up"),
    [
        ("Up", "BUY", 0.60, 0.60, 10),
        ("Up", "SELL", 0.60, 0.60, -10),
        ("Down", "BUY", 0.40, 0.60, -10),  # buying Down at d = selling Up at 1 - d
        ("Down", "SELL", 0.40, 0.60, 10),
    ],
)
def test_up_terms(outcome, side, price, p_up, q_up):
    r = up_terms(df([rec("t", "w", outcome, side, price, 10)])).row(0, named=True)
    assert r["p_up"] == pytest.approx(p_up)
    assert r["q_up"] == q_up


def test_maker_pnl_equals_minus_taker_pnl_across_books():
    # Taker SELL Down 5.24 @ 0.99 against maker BUY Down (same book), and taker BUY Up
    # 10 @ 0.55 against two makers: one SELL Up, one BUY Down @ 0.45 (cross-book).
    taker = [rec("a", "T1", "Down", "SELL", 0.99, 5.24), rec("b", "T2", "Up", "BUY", 0.55, 10)]
    makers = [rec("a", "M1", "Down", "BUY", 0.99, 5.24), rec("b", "M2", "Up", "SELL", 0.55, 4),
              rec("b", "M3", "Down", "BUY", 0.45, 6)]
    all_ = df(taker + makers)
    mk = split_maker_records(all_, df(taker))
    assert sorted(mk["proxy_wallet"].to_list()) == ["M1", "M2", "M3"]
    for pay in (0.0, 1.0):
        t = up_terms(df(taker)).select((pl.col("q_up") * (pay - pl.col("p_up"))).sum()).item()
        m = up_terms(mk).select((pl.col("q_up") * (pay - pl.col("p_up"))).sum()).item()
        assert m == pytest.approx(-t)


def test_split_is_a_multiset_difference():
    # A wallet that is both taker and maker with identical keys in one tx (self-trade).
    r = rec("x", "W", "Up", "BUY", 0.5, 1)
    mk = split_maker_records(df([r, r]), df([r]))
    assert mk.height == 1


def test_split_raises_when_taker_missing_from_full_feed():
    with pytest.raises(ValueError, match="missing"):
        split_maker_records(df([rec("a", "M", "Up", "SELL", .5, 1)]),
                            df([rec("b", "T", "Up", "BUY", .5, 1)]))
