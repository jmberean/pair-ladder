"""Expected cash for kill switch 11 (strategy/live/cash.py): flows, fees, lag, tolerance."""
import pytest

from strategy.live.cash import CashModel, fill_flow, payout, taker_fee_gross


def test_fill_flows_by_intent_in_up_terms():
    assert fill_flow("ORDER_INTENT_BUY_LONG", 0.60, 2) == pytest.approx(-1.2)
    assert fill_flow("ORDER_INTENT_SELL_LONG", 0.60, 2) == pytest.approx(1.2)
    assert fill_flow("ORDER_INTENT_BUY_SHORT", 0.60, 2) == pytest.approx(-0.8)   # buys Down at 0.40
    assert fill_flow("ORDER_INTENT_SELL_SHORT", 0.60, 2) == pytest.approx(0.8)
    with pytest.raises(ValueError):
        fill_flow("ORDER_INTENT_NOPE", 0.5, 1)


def test_payouts_for_long_and_short_positions():
    assert payout(3.0, 1.0) == 3.0 and payout(3.0, 0.0) == 0.0
    assert payout(-2.0, 0.0) == 2.0 and payout(-2.0, 1.0) == 0.0
    assert payout(0.0, 1.0) == 0.0


def test_taker_fee_is_rounded_to_the_cent_before_the_rebate():
    assert taker_fee_gross(0.0695, 4, 0.61) == pytest.approx(0.07)


def test_posted_flows_are_explained_and_re_anchor_the_model():
    m = CashModel(0.02, 180.0, False)
    assert m.check(0.0, 35.0, 0.0).status == "explained"
    m.flow(10.0, fill_flow("ORDER_INTENT_BUY_LONG", 0.6, 2))
    c = m.check(11.0, 33.8, 0.0)
    assert c.status == "explained" and abs(c.diff) < 1e-9
    assert m.base == pytest.approx(33.8) and not m.flows


def test_unposted_flow_is_pending_within_the_lag_then_unexplained():
    m = CashModel(0.02, 180.0, False)
    m.check(0.0, 35.0, 0.0)
    m.flow(10.0, -1.2)                          # a buy the venue has not posted yet
    assert m.check(11.0, 35.0, 0.0).status == "pending"
    assert m.pending
    assert m.check(200.0, 35.0, 0.0).status == "unexplained"   # the lag has run out


def test_unexplained_change_keeps_the_anchor_so_it_stays_visible():
    m = CashModel(0.02, 180.0, False)
    m.check(0.0, 35.0, 0.0)
    c = m.check(1.0, 30.0, 0.0)
    assert c.status == "unexplained" and c.diff == pytest.approx(-5.0)
    assert m.base == 35.0


def test_fee_uncertainty_widens_the_tolerance_for_the_rebate():
    m = CashModel(0.02, 180.0, False)
    m.check(0.0, 35.0, 0.0)
    m.taker_fee(10.0, gross=0.10, rebate=0.70)  # modelled net: 0.03
    # the venue charged the gross 0.10 (rebate not applied): explained by the slack
    assert m.check(11.0, 34.90, 0.0).status == "explained"


def test_reserve_mode_moves_the_expectation_with_the_reserved_cost():
    m = CashModel(0.02, 180.0, True)
    m.check(0.0, 35.0, 0.0)
    # a bid resting 1 at 0.50 reserves 0.50: the venue balance holds it back
    assert m.check(1.0, 34.5, 0.5).status == "explained"
    # it fills: cash debited, reservation released
    m.flow(2.0, -0.5)
    assert m.check(3.0, 34.5, 0.0).status == "explained"


def test_resync_request_re_anchors_on_the_next_read():
    m = CashModel(0.02, 180.0, False)
    m.check(0.0, 35.0, 0.0)
    m.check(1.0, 30.0, 0.0)                     # unexplained
    m.request_resync()
    c = m.check(2.0, 30.0, 0.0)
    assert c.status == "explained" and m.base == 30.0
