from app.services.position_check import check_position
from tests.conftest import make_book


def test_stop_loss_boundary_reports_partial_bid_depth(clock, config):
    pos = {'token_id': 'Y', 'current_size': '5', 'avg_price': '0.80'}
    book = make_book(clock.now(), bids=[('0.70', '2')], asks=[('0.74', '10')])
    row = check_position(pos, book, config, clock.now(), fee_rate='0.01', min_size='1')
    assert row['status'] == 'STOP_LOSS'
    assert row['reason'] == 'POINTS'
    assert row['covered_qty'] == '2.00000000'
    assert row['estimated_proceeds'] == '1.39580000'
    assert row['full_exit_covered'] is False


def test_profit_check_prefers_explicit_target(clock, config):
    pos = {'token_id': 'Y', 'current_size': '5', 'avg_price': '0.80'}
    book = make_book(clock.now(), bids=[('0.96', '50')], asks=[('0.97', '10')])
    kwargs = {'fee_rate': '0.01', 'min_size': '5'}
    assert check_position(pos, book, config, clock.now(), take_profit='0.97', **kwargs)['status'] == 'NO_TRIGGER'
    assert check_position(pos, book, config, clock.now(), take_profit='0.96', **kwargs)['reason'] == 'TARGET'
    assert check_position(pos, book, config, clock.now(), **kwargs)['reason'] == 'SMALL_UPSIDE'


def test_stale_quotes_and_redeemable_positions_are_not_trade_signals(clock, config):
    pos = {'token_id': 'Y', 'current_size': '5', 'avg_price': '0.80'}
    book = make_book(clock.now(), bids=[('0.70', '50')], asks=[('0.74', '10')])
    book.source = 'SNAPSHOT'
    assert check_position(pos, book, config, clock.now())['reason'] == 'NO_FRESH_BOOK'
    assert check_position({**pos, 'redeemable': True}, None, config, clock.now())['status'] == 'REDEEMABLE'


def test_missing_cost_and_small_position(clock, config):
    book = make_book(clock.now(), bids=[('0.70', '50')], asks=[('0.74', '10')])
    pos = {'token_id': 'Y', 'current_size': '2', 'avg_price': '0.80'}
    assert check_position({**pos, 'avg_price': None}, book, config, clock.now())['reason'] == 'NO_COST'
    row = check_position(pos, book, config, clock.now(), min_size='5')
    assert row['status'] == 'STOP_LOSS'
    assert row['below_minimum'] is True
    assert row['estimated_proceeds'] is None


def test_live_book_with_old_update_timestamp_is_still_usable(clock, config):
    from datetime import datetime, timezone
    pos = {'token_id': 'Y', 'current_size': '5', 'avg_price': '0.80'}
    old_book = make_book(datetime(2026, 12, 19, 11, 0, 0, tzinfo=timezone.utc),
                         bids=[('0.70', '50')], asks=[('0.74', '10')])
    old_book.source = 'LIVE'
    row = check_position(pos, old_book, config, clock.now())
    assert row['reason'] == 'POINTS' and row['status'] == 'STOP_LOSS'
