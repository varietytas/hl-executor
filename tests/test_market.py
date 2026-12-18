from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

import pytest
from hl_executor.market import (
    MarketSpec,
    OrderValidationError,
    is_dust,
    round_price,
    tick_size,
    to_decimal,
    validate_order_value,
    validate_size,
)


BRENT = MarketSpec(coin='xyz:BRENTOIL', asset_id=110049, sz_decimals=2)
BTC = MarketSpec(coin='BTC', asset_id=0, sz_decimals=5)


class TestTickSize:
    def test_brent_tick_is_one_cent(self) -> None:

        assert tick_size(Decimal('110.41'), BRENT.sz_decimals) == Decimal('0.01')

    def test_btc_tick_is_one_dollar(self) -> None:

        assert tick_size(Decimal('100000'), BTC.sz_decimals) == Decimal('1')

    def test_tick_follows_price_magnitude(self) -> None:
        '''With 5 significant figures, 1234.5 has one decimal and 12.345 has three.'''

        assert tick_size(Decimal('1234.5'), 2) == Decimal('0.1')
        assert tick_size(Decimal('12.345'), 2) == Decimal('0.001')

    def test_decimals_are_capped_by_size_decimals(self) -> None:
        '''6 - szDecimals gives 1 decimal, even though 5 significant figures would allow 4.'''

        assert tick_size(Decimal('1.2345'), 5) == Decimal('0.1')


class TestRoundPrice:
    def test_floor_and_ceiling(self) -> None:

        assert round_price(Decimal('110.4137'), 2, ROUND_FLOOR) == Decimal('110.41')
        assert round_price(Decimal('110.4137'), 2, ROUND_CEILING) == Decimal('110.42')

    def test_integer_prices_for_expensive_markets(self) -> None:

        assert round_price(Decimal('100000.4'), 5, ROUND_FLOOR) == Decimal('100000')


class TestValidateSize:
    def test_accepts_exact_decimals(self) -> None:

        assert validate_size('135.75', BRENT) == Decimal('135.75')

    def test_rejects_extra_decimals(self) -> None:

        with pytest.raises(OrderValidationError, match='too many decimals'):
            validate_size('135.748', BRENT)

    def test_accepts_harmless_trailing_zeros(self) -> None:

        assert validate_size('135.750', BRENT) == Decimal('135.750')

    def test_accepts_integers(self) -> None:

        assert validate_size(3, BRENT) == Decimal('3')

    def test_rejects_float_input(self) -> None:

        with pytest.raises(OrderValidationError, match='Floats'):
            validate_size(135.75, BRENT)

    @pytest.mark.parametrize('bad_value', ['0', '-1', 'abc', 'NaN', 'Infinity'])
    def test_rejects_bad_values(self, bad_value: str) -> None:

        with pytest.raises(OrderValidationError):
            validate_size(bad_value, BRENT)


class TestToDecimal:
    def test_string_keeps_exact_value(self) -> None:

        assert to_decimal('0.1') + to_decimal('0.2') == Decimal('0.3')


class TestOrderValue:
    def test_accepts_value_in_range(self) -> None:

        value = validate_order_value(Decimal('1.5'), Decimal('110'), Decimal('1000'))
        assert value == Decimal('165')

    def test_rejects_below_minimum(self) -> None:

        with pytest.raises(OrderValidationError, match='below the minimum'):
            validate_order_value(Decimal('0.05'), Decimal('110'), Decimal('1000'))

    def test_rejects_above_cap(self) -> None:

        with pytest.raises(OrderValidationError, match='above the safety cap'):
            validate_order_value(Decimal('100'), Decimal('110'), Decimal('1000'))


class TestDust:
    def test_small_remainder_is_dust(self) -> None:

        assert is_dust(Decimal('0.05'), Decimal('110')) is True

    def test_normal_remainder_is_not_dust(self) -> None:

        assert is_dust(Decimal('1'), Decimal('110')) is False
