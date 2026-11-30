"""End-to-end census on a tiny synthetic dataset with hand-checked numbers."""

import dataclasses
import json

import polars as pl
import pytest

from census.maker_census import e2_decision, run_census
from census.stats import RatioStat
from recorder.store import TRADE_SCHEMA

FEE = json.dumps({"exponent": 1, "rate": 0.05, "takerOnly": True}, separators=(",", ":"))


def market(ws, up_won, fee=FEE):
    return {"window_start": ws, "slug": f"btc-updown-5m-{ws}", "up_won": up_won,
            "fee_schedule": fee, "fee_type": "f", "tick": 0.01, "min_size": 5.0,
            "crypto_market_config": "{}", "resolution_source": "s", "description_sha256": "h"}


def t(tx, ws, sec, wallet, outcome, side, price, size):
    return {"transaction_hash": tx, "proxy_wallet": wallet, "token_id": outcome,
            "outcome": outcome, "outcome_index": 0 if outcome == "Up" else 1, "side": side,
            "price": price, "size": size, "timestamp": ws + sec, "window_start": ws}


def test_census_numbers(btc5m, params):
    # Window 0 (Up wins): taker buys 100 Up @ 0.40 at 30 s from maker A -> maker -60.
    # Window 300 (Down wins): taker buys 100 Up @ 0.60 at 250 s from maker B -> maker +60.
    #                         taker sells 50 Down @ 0.70 pre-window from maker A
    #                         (= taker long Up 50 @ 0.30) -> maker +15.
    markets = pl.DataFrame([market(0, True), market(300, False)])
    taker = [t("a", 0, 30, "T", "Up", "BUY", 0.40, 100),
             t("b", 300, 250, "T", "Up", "BUY", 0.60, 100),
             t("c", 300, -20, "T", "Down", "SELL", 0.70, 50)]
    makers = [t("a", 0, 30, "A", "Up", "SELL", 0.40, 100),
              t("b", 300, 250, "B", "Down", "BUY", 0.40, 100),
              t("c", 300, -20, "A", "Down", "BUY", 0.70, 50)]
    tk = pl.DataFrame(taker, schema=TRADE_SCHEMA)
    al = pl.DataFrame(taker + makers, schema=TRADE_SCHEMA)
    res = run_census(markets, tk, al, btc5m, params)

    assert len(res.regimes) == 1 and res.rule_changes == []
    r = res.regimes[0]
    assert r.n_windows == 2 and r.up_wins == 1
    assert r.overall.pnl == pytest.approx(15.0)
    assert r.overall.edge_c == pytest.approx(100 * 15 / 250)
    assert r.maker_minus_taker_pnl == pytest.approx(0.0)
    assert r.taker_notional == pytest.approx(40 + 60 + 35)
    assert r.est_taker_fees == pytest.approx(0.05 * (100 * .24 + 100 * .24 + 50 * .21))
    by_time = dict(r.by_time)
    assert by_time["0-60"].edge_c == pytest.approx(-60.0)
    assert by_time["240-270"].edge_c == pytest.approx(60.0)
    assert by_time["pre"].edge_c == pytest.approx(30.0)
    assert r.e8_pre is not None and r.e8_pre.edge_c == pytest.approx(30.0)
    # Target buckets: the 30 s and 250 s fills, both with |p - 0.5| = 0.10.
    assert r.e2.stat.pnl == pytest.approx(0.0)
    assert r.e2.decision == "STOP"
    assert r.wallets is not None and r.wallets.n_wallets == 2


def test_census_splits_rule_regimes(btc5m, params):
    fee2 = FEE.replace("0.05", "0.07")
    markets = pl.DataFrame([market(0, True), market(300, False, fee2)])
    tk = pl.DataFrame([t("a", 0, 30, "T", "Up", "BUY", .5, 10),
                       t("b", 300, 30, "T", "Up", "BUY", .5, 10)], schema=TRADE_SCHEMA)
    res = run_census(markets, tk, None, btc5m, params)
    assert len(res.regimes) == 2
    assert len(res.rule_changes) == 1


def test_unresolved_windows_are_excluded(btc5m, params):
    markets = pl.DataFrame([market(0, True), market(300, None)])
    tk = pl.DataFrame([t("a", 0, 30, "T", "Up", "BUY", .5, 10),
                       t("b", 300, 30, "T", "Up", "BUY", .5, 10)], schema=TRADE_SCHEMA)
    res = run_census(markets, tk, None, btc5m, params)
    assert res.regimes[0].n_windows == 1


def _s(edge, lo):
    return RatioStat(100, 1e6, 0.0, edge, 0.1, 5.0, lo, edge + 0.3)


@pytest.mark.parametrize(
    ("edge", "lo", "decision"),
    [(0.25, 0.10, "STOP"), (0.6, 0.0, "STOP"), (0.6, 0.25, "GO"), (0.5, 0.2, "GO"),
     (0.4, 0.1, "EXTEND"), (0.6, 0.15, "EXTEND")],
)
def test_e2_bands(params, edge, lo, decision):
    assert e2_decision(_s(edge, lo), params).decision == decision


def _two_day_data():
    day = 86400
    markets = pl.DataFrame([market(0, True), market(300, False), market(day, True),
                            market(day + 300, False)])
    taker, makers = [], []
    for i, (ws, sec, price, size) in enumerate([(0, 30, .40, 100), (300, 250, .60, 50),
                                                (day, 100, .45, 80), (day + 300, 200, .55, 70)]):
        taker.append(t(f"x{i}", ws, sec, "T", "Up", "BUY", price, size))
        makers.append(t(f"x{i}", ws, sec, "A" if i % 2 else "B", "Up", "SELL", price, size))
    return (markets, pl.DataFrame(taker, schema=TRADE_SCHEMA),
            pl.DataFrame(taker + makers, schema=TRADE_SCHEMA))


def test_chunked_wallet_split_matches_in_memory(btc5m, params):
    import numpy as np

    from census.maker_census import prepare_markets, wallet_split
    from census.wallets import wallet_split_chunked

    markets, tk, al = _two_day_data()
    p = dataclasses.replace(params, bootstrap_reps=0, top_wallets=1)
    pm = prepare_markets(markets)

    def load(table, a, b):
        df = tk if table == "trades_taker" else al
        return df.filter(pl.col("window_start").is_between(a, b - 1))

    split, recon = wallet_split_chunked(load, pm, btc5m, p, np.random.default_rng(0))
    from census.maker_census import maker_fills
    mf = maker_fills(pm, al, tk, btc5m, p)
    ref = wallet_split(mf, pm["window_start"].to_numpy(), btc5m, p, np.random.default_rng(0))
    assert split.top == ref.top and split.n_wallets == ref.n_wallets
    assert split.top_stat.edge_c == pytest.approx(ref.top_stat.edge_c)
    assert split.rest_stat.edge_c == pytest.approx(ref.rest_stat.edge_c)
    assert recon == pytest.approx(0.0)


def test_weekly_blocks(btc5m, params):
    markets, tk, _ = _two_day_data()
    res = run_census(markets, tk, None, btc5m, dataclasses.replace(params, bootstrap_reps=0))
    r = res.regimes[0]
    assert len(r.blocks) == 1 and r.blocks[0][0].endswith("+4w")
    assert r.blocks_positive == int(r.blocks[0][1].edge_c > 0)


def test_cells_built_per_day_equal_cells_built_at_once(btc5m, params):
    from census.maker_census import census_cells, prepare_markets, run_census_cells

    markets, tk, _ = _two_day_data()
    p = dataclasses.replace(params, bootstrap_reps=0)
    pm = prepare_markets(markets)
    whole = run_census_cells(pm, census_cells(pm, tk, btc5m, p), btc5m, p).regimes[0]
    parts = []
    for lo, hi in ((0, 86400), (86400, 2 * 86400)):
        mk = pm.filter(pl.col("window_start").is_between(lo, hi - 1))
        parts.append(census_cells(mk, tk.filter(pl.col("window_start").is_between(lo, hi - 1)),
                                  btc5m, p))
    split = run_census_cells(pm, pl.concat(parts), btc5m, p).regimes[0]
    for x, y in [(split.overall, whole.overall), *[(a[1], b[1]) for a, b in
                                                    zip(split.by_time, whole.by_time,
                                                        strict=True)]]:
        assert (x.n_windows, x.shares) == (y.n_windows, y.shares)
        assert x.pnl == pytest.approx(y.pnl) and x.edge_c == pytest.approx(y.edge_c)
    assert split.taker_fills == whole.taker_fills == 4
