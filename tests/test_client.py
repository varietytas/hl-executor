from decimal import Decimal

import pytest
from hl_executor.client import parse_bbo, parse_cancel_response, parse_fills, parse_order_response, to_float
from hl_executor.models import Bbo, OrderStatus


def order_response(status: object) -> dict:
    '''Wrap one order status into the exchange answer format.'''

    return {'status': 'ok', 'response': {'type': 'order', 'data': {'statuses': [status]}}}


class TestParseOrderResponse:
    def test_resting(self) -> None:

        result = parse_order_response(order_response({'resting': {'oid': 77738308}}))

        assert result.status is OrderStatus.RESTING
        assert result.oid == 77738308

    def test_filled(self) -> None:

        result = parse_order_response(order_response({'filled': {'totalSz': '0.02', 'avgPx': '1891.4', 'oid': 77747314}}))

        assert result.status is OrderStatus.FILLED
        assert result.filled_size == Decimal('0.02')
        assert result.oid == 77747314

    def test_error_text_is_kept(self) -> None:

        result = parse_order_response(order_response({'error': 'Order must have minimum value of $10.'}))

        assert result.status is OrderStatus.REJECTED
        assert result.error == 'Order must have minimum value of $10.'
        assert result.would_cross is False

    def test_post_only_rejection_is_marked_as_crossing(self) -> None:

        error = 'Post only order would have immediately matched, bbo was 1881.0/1881.1. asset=4'
        result = parse_order_response(order_response({'error': error}))

        assert result.status is OrderStatus.REJECTED
        assert result.would_cross is True

    def test_request_level_error(self) -> None:

        result = parse_order_response({'status': 'err', 'response': 'Too many requests.'})

        assert result.status is OrderStatus.REJECTED
        assert result.error == 'Too many requests.'

    def test_success_without_order_id(self) -> None:

        result = parse_order_response(order_response('success'))

        assert result.status is OrderStatus.RESTING
        assert result.oid is None

    def test_empty_statuses_are_rejected(self) -> None:

        result = parse_order_response({'status': 'ok', 'response': {'type': 'order', 'data': {'statuses': []}}})

        assert result.status is OrderStatus.REJECTED


class TestParseCancelResponse:
    def test_success(self) -> None:

        assert parse_cancel_response(order_response('success')) is True

    def test_order_already_gone(self) -> None:

        response = order_response({'error': 'Order was never placed, already canceled, or filled. asset=4'})

        assert parse_cancel_response(response) is False

    def test_request_level_error_raises(self) -> None:

        with pytest.raises(RuntimeError, match='Cancel request failed'):
            parse_cancel_response({'status': 'err', 'response': 'Too many requests.'})


class TestParseBbo:
    def test_both_sides(self) -> None:

        data = {
            'coin': 'BTC',
            'time': 1700000000000,
            'bbo': [{'px': '100000.0', 'sz': '1.5', 'n': 3}, {'px': '100001.0', 'sz': '2.0', 'n': 4}],
        }

        assert parse_bbo(data) == Bbo(Decimal('100000.0'), Decimal('1.5'), Decimal('100001.0'), Decimal('2.0'), 1700000000000)

    def test_empty_side_gives_none(self) -> None:

        assert parse_bbo({'coin': 'BTC', 'time': 1, 'bbo': [None, {'px': '1', 'sz': '1', 'n': 1}]}) is None


class TestParseFills:
    def test_keeps_only_the_requested_market(self) -> None:

        raw = [
            {'coin': 'BTC', 'px': '100000.0', 'sz': '0.0002', 'time': 5, 'oid': 7, 'tid': 11, 'crossed': False, 'fee': '-0.001'},
            {'coin': 'ETH', 'px': '3000.0', 'sz': '1', 'time': 6, 'oid': 8, 'tid': 12, 'crossed': True, 'fee': '0.5'},
        ]

        fills = parse_fills(raw, 'BTC')

        assert len(fills) == 1
        assert fills[0].tid == 11
        assert fills[0].price == Decimal('100000.0')
        assert fills[0].size == Decimal('0.0002')
        assert fills[0].fee == Decimal('-0.001')
        assert fills[0].crossed is False


class TestToFloat:
    def test_exact_values_pass(self) -> None:

        assert to_float(Decimal('110.41')) == 110.41
        assert to_float(Decimal('0.00001')) == 0.00001

    def test_string_of_the_float_matches_the_decimal(self) -> None:

        assert Decimal(repr(to_float(Decimal('135.75')))) == Decimal('135.75')
