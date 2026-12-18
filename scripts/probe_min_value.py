'''
Probe how the exchange treats orders below the minimum order value (10 USD) and a rejected modify.

1. A new post-only order below the minimum: expected to be rejected, this confirms the rule.
2. Modify of a resting order: to a size below the minimum, then a price change of that small order,
   and finally a price that would cross, to see whether the old order survives a rejected modify.
3. Closing a position worth less than the minimum with reduce-only IOC orders: the exact leftover,
   and an order larger than the leftover (above the minimum), which the exchange may cut to the position.

Probes 1 and 2 place orders far from the market, so they cannot fill (the would-cross modify aims at the ask,
it is the same risk as in probe_exchange.py). Probe 3 opens a position of about 20 USD with an IOC order
and closes it again, which costs a little testnet fee. The account must have no open position in the market.

Usage:
    python scripts/probe_min_value.py --config config/testnet.yaml
'''

import argparse
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from hl_executor.client import ALO, IOC, HyperliquidClient, parse_order_response, to_float
from hl_executor.config import load_config, load_credentials
from hl_executor.logging_setup import setup_logging
from hl_executor.market import round_price
from hl_executor.models import OrderStatus


SMALL_USD = Decimal('4')    # Below the minimum order value.
NORMAL_USD = Decimal('15')  # Above the minimum order value.
FAR = Decimal('0.02')       # Distance of resting probe orders from the market.
STEP = Decimal('0.001')     # Small price move for the modify probes.


def best_prices(client: HyperliquidClient) -> tuple[Decimal, Decimal]:
    '''Fresh best bid and best ask from REST.'''

    levels = client.exchange.info.l2_snapshot(client.coin)['levels']
    return Decimal(levels[0][0]['px']), Decimal(levels[1][0]['px'])


def size_for(client: HyperliquidClient, usd: Decimal, price: Decimal, rounding: str) -> Decimal:
    '''Size in contracts worth about the given USD amount.'''

    return (usd / price).quantize(Decimal(10) ** -client.spec.sz_decimals, rounding=rounding)


def tick(client: HyperliquidClient, price: Decimal, rounding: str = ROUND_FLOOR) -> Decimal:
    '''Round a computed price to a valid tick.'''

    return round_price(price, client.spec.sz_decimals, rounding)


def send(client: HyperliquidClient, is_buy: bool, size: Decimal, price: Decimal, tif: dict[str, Any], reduce_only: bool = False) -> Any:
    '''Raw order request, the answer is returned as the exchange sent it.'''

    return client.exchange.order(client.coin, is_buy, to_float(size), to_float(price), tif, reduce_only)


def modify(client: HyperliquidClient, oid: int, is_buy: bool, size: Decimal, price: Decimal, reduce_only: bool = False) -> Any:
    '''Raw modify request of a post-only order.'''

    return client.exchange.modify_order(oid, client.coin, is_buy, to_float(size), to_float(price), ALO, reduce_only)


def resting_oid(response: Any, fallback: int | None = None) -> int | None:
    '''Order id if the answer says the order is resting, otherwise None.'''

    result = parse_order_response(response)
    if result.status is not OrderStatus.RESTING:
        return None
    return result.oid if result.oid is not None else fallback


def position_size(client: HyperliquidClient) -> Decimal:
    '''Signed position size of the market, zero if there is none.'''

    state = client.exchange.info.user_state(client.account_address)
    for item in state['assetPositions']:
        if item['position']['coin'] == client.coin:
            return Decimal(item['position']['szi'])
    return Decimal(0)


def probe_new_below_minimum(client: HyperliquidClient) -> None:
    '''Probe 1: a new post-only order below the minimum.'''

    bid, _ = best_prices(client)
    price = tick(client, bid * (1 - FAR))
    size = size_for(client, SMALL_USD, price, ROUND_FLOOR)
    response = send(client, True, size, price, ALO)
    print(f'1. New post-only buy, {size} at {price} ({size * price:.2f} USD): {response}')
    oid = resting_oid(response)
    if oid is not None:
        print(f'   It was accepted, cancelled: {client.cancel(oid)}')

    # An opening IOC order below the minimum. If it is accepted it fills, so the position is closed afterwards.
    _, ask = best_prices(client)
    price = tick(client, ask * (1 + 2 * STEP), ROUND_CEILING)
    size = size_for(client, SMALL_USD, price, ROUND_FLOOR)
    try:
        response = send(client, True, size, price, IOC)
        print(f'   New IOC buy, {size} at {price} ({size * price:.2f} USD): {response}')
    finally:
        close_position(client)


def probe_modify(client: HyperliquidClient) -> None:
    '''Probe 2: modify to a crossing price, below the minimum, and a price change of the small order.'''

    bid, ask = best_prices(client)
    price = tick(client, bid * (1 - FAR))
    normal = size_for(client, NORMAL_USD, price, ROUND_CEILING)
    small = size_for(client, SMALL_USD, price, ROUND_FLOOR)

    response = send(client, True, normal, price, ALO)
    print(f'2. Resting buy, {normal} at {price} ({normal * price:.2f} USD): {response}')
    oid = resting_oid(response)
    if oid is None:
        print('   The order did not rest, the probe is skipped.')
        return

    try:
        # The would-cross modify goes last: the first run showed that a rejected modify removes the order.
        shrink = modify(client, oid, True, small, price)
        print(f'   Modify to size {small} ({small * price:.2f} USD), same price: {shrink}')
        shrunk_oid = resting_oid(shrink, oid)
        oid = shrunk_oid or oid

        if shrunk_oid is not None:
            new_price = tick(client, price * (1 + STEP))
            move = modify(client, oid, True, small, new_price)
            print(f'   Modify of the small order to price {new_price}: {move}')
            oid = resting_oid(move, oid) or oid
        print(f'   Is the order still on the book after the modifies? Cancel: {client.cancel(oid)}')

        # Second order for the would-cross modify, to repeat the finding that the old order is removed.
        response = send(client, True, normal, price, ALO)
        oid = resting_oid(response)
        if oid is not None:
            crossing = modify(client, oid, True, normal, ask)
            print(f'   Modify of a new order to the ask {ask} (would cross): {crossing}')
            oid = resting_oid(crossing, oid) or oid  # An accepted modify gives a new order id.
            print(f'   Cancel of the original order afterwards (False means it is gone): {client.cancel(oid)}')
            oid = None
    finally:
        if oid is not None:
            print(f'   Final cancel of {oid}: {client.cancel(oid)}')


def probe_close_below_minimum(client: HyperliquidClient) -> None:
    '''Probe 3: closing a position that is worth less than the minimum. Opens a position and always closes it.'''

    bid, ask = best_prices(client)
    opened = size_for(client, Decimal('20'), ask, ROUND_CEILING)
    cut = size_for(client, Decimal('12'), ask, ROUND_CEILING)
    left = opened - cut
    if not 0 < left * ask < 10:
        print(f'3. Skipped: the leftover {left} is worth {left * ask:.2f} USD, not below the minimum.')
        return

    open_price = tick(client, ask * (1 + 2 * STEP), ROUND_CEILING)
    response = send(client, True, opened, open_price, IOC)
    print(f'3. Opening buy, {opened} at {open_price}: {response}')
    try:
        print(f'   Position: {position_size(client)}')

        # Reduce the position by more than the minimum, so that less than the minimum is left.
        price = tick(client, bid * (1 - 2 * STEP))
        response = send(client, False, cut, price, IOC, reduce_only=True)
        print(f'   Reduce-only IOC sell {cut} ({cut * price:.2f} USD): {response}')
        position = position_size(client)
        print(f'   Position: {position} ({position * ask:.2f} USD)')
        if not 0 < position * ask < 10:
            return

        # The whole leftover, which is worth less than the minimum.
        response = send(client, False, position, price, IOC, reduce_only=True)
        print(f'   Reduce-only IOC sell of the whole leftover {position}: {response}')
        position = position_size(client)
        print(f'   Position: {position}')
        if position == 0:
            return

        # Larger than the leftover and above the minimum, the exchange may cut it to the position.
        larger = size_for(client, Decimal('12'), bid, ROUND_CEILING)
        response = send(client, False, larger, price, IOC, reduce_only=True)
        print(f'   Reduce-only IOC sell {larger}, larger than the leftover {position}: {response}')
        print(f'   Position: {position_size(client)}')
    finally:
        close_position(client)


def close_position(client: HyperliquidClient) -> None:
    '''Close whatever is left of the position with a reduce-only IOC order.'''

    position = position_size(client)
    if position == 0:
        print('   No position left.')
        return

    bid, ask = best_prices(client)
    is_buy = position < 0
    if is_buy:
        price = tick(client, ask * (1 + 5 * STEP), ROUND_CEILING)
    else:
        price = tick(client, bid * (1 - 5 * STEP))
    response = send(client, is_buy, abs(position), price, IOC, reduce_only=True)
    print(f'   Closing the position {position}: {response}')
    print(f'   Position now: {position_size(client)} (anything left must be closed by hand in the web UI)')


def main() -> None:
    '''Run the probes one by one, a failure of one does not stop the next.'''

    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='config/testnet.yaml')
    args = parser.parse_args()

    setup_logging()
    config = load_config(args.config)
    address, private_key = load_credentials(config)
    client = HyperliquidClient(config, address, private_key)

    if position_size(client) != 0:
        raise SystemExit(f'There is an open {config.coin} position, close it first.')

    for probe in (probe_new_below_minimum, probe_modify, probe_close_below_minimum):
        try:
            probe(client)
        except Exception as error:
            print(f'   {probe.__name__} stopped with an error: {error!r}')


if __name__ == '__main__':
    main()
