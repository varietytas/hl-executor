'''Market rules of Hyperliquid perps: tick size, lot size, order value. Pure functions, no network.'''

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, InvalidOperation


MAX_PERP_DECIMALS = 6
MAX_SIGNIFICANT_FIGURES = 5
MIN_ORDER_USD = Decimal('10')


class OrderValidationError(ValueError):
    '''The requested order does not satisfy the exchange rules.'''


@dataclass(frozen=True)
class MarketSpec:
    coin: str
    asset_id: int
    sz_decimals: int
    is_delisted: bool = False


def to_decimal(value: str | int | Decimal) -> Decimal:
    '''Convert a string, int or Decimal to Decimal. Floats are rejected on purpose.'''

    if isinstance(value, float):
        raise OrderValidationError('Floats are not accepted, pass a string or Decimal.')
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        raise OrderValidationError(f'Cannot parse {value!r} as a number.') from None
    if not number.is_finite():
        raise OrderValidationError(f'Number must be finite, got {value!r}.')
    return number


def validate_size(value: str | int | Decimal, spec: MarketSpec) -> Decimal:
    '''Return the size as Decimal or raise if it needs more decimals than the market allows.'''

    size = to_decimal(value)
    if size <= 0:
        raise OrderValidationError(f'Size must be positive, got {size}.')

    # Normalizing drops harmless trailing zeros, so '135.750' is accepted for two decimals.
    if size.normalize().as_tuple().exponent < -spec.sz_decimals:
        raise OrderValidationError(
            f'Size {size} has too many decimals, {spec.coin} allows {spec.sz_decimals}.'
        )
    return size


def price_decimals(price: Decimal, sz_decimals: int) -> int:
    '''Number of decimals allowed for a price: at most 5 significant figures and 6 - szDecimals decimals.'''

    from_significant_figures = MAX_SIGNIFICANT_FIGURES - 1 - price.adjusted()
    allowed = min(MAX_PERP_DECIMALS - sz_decimals, from_significant_figures)
    # Integer prices are always allowed, so the tick never goes above 1.
    return max(allowed, 0)


def tick_size(price: Decimal, sz_decimals: int) -> Decimal:
    '''Smallest allowed price step at the given price level.'''

    return Decimal(10) ** -price_decimals(price, sz_decimals)


def round_price(price: Decimal, sz_decimals: int, rounding: str = ROUND_FLOOR) -> Decimal:
    '''Round a price we compute ourselves (for example the IOC limit) to a valid tick.'''

    tick = tick_size(price, sz_decimals)
    return price.quantize(tick, rounding=rounding)


def order_value(size: Decimal, price: Decimal) -> Decimal:
    '''Order value in USD.'''

    return size * price


def validate_order_value(size: Decimal, price: Decimal, max_order_usd: Decimal) -> Decimal:
    '''Check the order value against the exchange minimum and our own safety cap.'''

    value = order_value(size, price)
    if value < MIN_ORDER_USD:
        raise OrderValidationError(f'Order value {value:.2f} USD is below the minimum of {MIN_ORDER_USD} USD.')
    if value > max_order_usd:
        raise OrderValidationError(f'Order value {value:.2f} USD is above the safety cap of {max_order_usd} USD.')
    return value


def is_dust(size: Decimal, price: Decimal) -> bool:
    '''A remainder too small to be placed or taken is treated as filled.'''

    return order_value(size, price) < MIN_ORDER_USD
