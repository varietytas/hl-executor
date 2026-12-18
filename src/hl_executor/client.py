'''The only module that talks to the Hyperliquid SDK: orders over REST, quotes and fills over websocket.'''

import logging
import queue
from dataclasses import replace
from decimal import Decimal
from typing import Any

from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants
from hyperliquid.websocket_manager import WebsocketManager

from hl_executor.config import Config, ConfigError
from hl_executor.logging_setup import log_ok
from hl_executor.market import MarketSpec
from hl_executor.models import Bbo, Fill, OrderResult, OrderStatus, Side


log = logging.getLogger('client')

NETWORK_URLS = {
    'testnet': constants.TESTNET_API_URL,
    'mainnet': constants.MAINNET_API_URL,
}
ALO = {'limit': {'tif': 'Alo'}}
IOC = {'limit': {'tif': 'Ioc'}}


def to_float(value: Decimal) -> float:
    '''Convert to the float the SDK expects, refusing any value that would not survive the trip.'''

    number = float(value)
    if Decimal(repr(number)) != value:
        raise ValueError(f'Value {value} cannot be represented exactly as a float.')
    return number


def parse_order_response(response: Any) -> OrderResult:
    '''Turn the exchange answer to a place or modify request into an OrderResult.'''

    if response.get('status') != 'ok':
        return OrderResult(OrderStatus.REJECTED, error=str(response.get('response', response)))

    statuses = response['response'].get('data', {}).get('statuses', [])
    if not statuses:
        return OrderResult(OrderStatus.REJECTED, error=f'Unexpected response: {response}')

    status = statuses[0]
    if status == 'success':
        # Some actions confirm without an order id, the caller fills it in.
        return OrderResult(OrderStatus.RESTING)
    if isinstance(status, dict) and 'resting' in status:
        return OrderResult(OrderStatus.RESTING, oid=status['resting']['oid'])
    if isinstance(status, dict) and 'filled' in status:
        filled = status['filled']
        return OrderResult(OrderStatus.FILLED, oid=filled['oid'], filled_size=Decimal(filled['totalSz']))

    error = status.get('error') if isinstance(status, dict) else None
    error = error or f'Unexpected status: {status}'
    return OrderResult(OrderStatus.REJECTED, error=error, would_cross='post only' in error.lower())


def parse_cancel_response(response: Any) -> bool:
    '''True if the order was cancelled, False if the exchange says it is already gone.'''

    if response.get('status') != 'ok':
        raise RuntimeError(f'Cancel request failed: {response}')
    statuses = response['response'].get('data', {}).get('statuses', [])
    return bool(statuses) and statuses[0] == 'success'


def parse_bbo(data: Any) -> Bbo | None:
    '''Parse the data of a bbo message. None if one of the sides is empty.'''

    bid, ask = data['bbo']
    if bid is None or ask is None:
        return None
    return Bbo(
        bid_px=Decimal(bid['px']),
        bid_sz=Decimal(bid['sz']),
        ask_px=Decimal(ask['px']),
        ask_sz=Decimal(ask['sz']),
        time_ms=data['time'],
    )


def parse_fills(raw_fills: list[Any], coin: str) -> list[Fill]:
    '''Parse the fills of one market from a userFills message. Fees are taken as USD.'''

    return [
        Fill(
            tid=raw['tid'],
            oid=raw['oid'],
            price=Decimal(raw['px']),
            size=Decimal(raw['sz']),
            fee=Decimal(raw['fee']),
            crossed=raw['crossed'],
            time_ms=raw['time'],
        )
        for raw in raw_fills
        if raw['coin'] == coin
    ]


class HyperliquidClient:
    '''Implements the ExchangeClient interface of the executor on top of the Hyperliquid SDK.'''

    def __init__(self, config: Config, account_address: str, api_private_key: str) -> None:

        self.coin = config.coin
        self.base_url = NETWORK_URLS[config.network]
        self.account_address = account_address
        self.events: queue.Queue[Bbo | Fill] = queue.Queue()
        self._ws: WebsocketManager | None = None

        # HIP-3 markets are named 'dex:COIN', standard markets have an empty dex.
        dex = config.coin.split(':')[0] if ':' in config.coin else ''
        self.exchange = Exchange(
            Account.from_key(api_private_key),
            self.base_url,
            account_address=account_address,
            perp_dexs=[dex],
        )
        self.spec = self._resolve_spec(dex)
        log_ok(log, 'Market %s resolved: asset id %d, size decimals %d.', self.spec.coin, self.spec.asset_id, self.spec.sz_decimals)

    def _resolve_spec(self, dex: str) -> MarketSpec:
        '''Look up the asset id, size decimals and delisting flag of the market.'''

        info = self.exchange.info
        entries = {entry['name']: entry for entry in info.meta(dex=dex)['universe']}
        if self.coin not in entries:
            raise ConfigError(f'Market {self.coin} was not found on {self.base_url}.')
        return MarketSpec(
            coin=self.coin,
            asset_id=info.name_to_asset(self.coin),
            sz_decimals=entries[self.coin]['szDecimals'],
            is_delisted=entries[self.coin].get('isDelisted', False),
        )

    def start(self) -> None:
        '''Open the quote and fill streams, starting from a fresh REST quote.'''

        self.events = queue.Queue()
        # The websocket only reports changes, so the first quote comes from REST.
        # It goes in before subscribing, which keeps the stream newer than the snapshot.
        levels = self.exchange.info.l2_snapshot(self.coin)['levels']
        initial = parse_bbo({'bbo': [levels[0][0] if levels[0] else None, levels[1][0] if levels[1] else None], 'time': 0})
        if initial:
            self.events.put(initial)

        self._ws = WebsocketManager(self.base_url)
        self._ws.daemon = True
        self._ws.start()
        self._ws.subscribe({'type': 'bbo', 'coin': self.coin}, self._on_bbo)
        self._ws.subscribe({'type': 'userFills', 'user': self.account_address}, self._on_fills)
        log_ok(log, 'Streams started for %s.', self.coin)

    def stop(self) -> None:
        '''Close the websocket.'''

        if self._ws:
            self._ws.stop()
            self._ws = None

    def next_event(self, timeout_s: float) -> Bbo | Fill | None:
        '''Return the next stream event or None if nothing arrived within the timeout.'''

        try:
            return self.events.get(timeout=max(timeout_s, 0))
        except queue.Empty:
            return None

    def place_alo(self, side: Side, size: Decimal, price: Decimal) -> OrderResult:
        '''Place a post-only order.'''

        return self._place(side, size, price, ALO)

    def place_ioc(self, side: Side, size: Decimal, price: Decimal) -> OrderResult:
        '''Place an immediate-or-cancel order.'''

        return self._place(side, size, price, IOC)

    def modify_alo(self, oid: int, side: Side, size: Decimal, price: Decimal) -> OrderResult:
        '''Change price and size of a resting post-only order. The order id may change.'''

        response = self.exchange.modify_order(oid, self.coin, side is Side.BUY, to_float(size), to_float(price), ALO)
        result = parse_order_response(response)
        if result.status is OrderStatus.RESTING and result.oid is None:
            result = replace(result, oid=oid)
        return result

    def cancel(self, oid: int) -> bool:
        '''Cancel an order. False means it could not be cancelled, which normally means it was filled.'''

        return parse_cancel_response(self.exchange.cancel(self.coin, oid))

    def _place(self, side: Side, size: Decimal, price: Decimal, order_type: dict[str, Any]) -> OrderResult:
        '''Send one limit order with the given time in force.'''

        response = self.exchange.order(self.coin, side is Side.BUY, to_float(size), to_float(price), order_type)
        return parse_order_response(response)

    def _on_bbo(self, message: Any) -> None:
        '''Websocket callback: queue the new quote.'''

        try:
            bbo = parse_bbo(message['data'])
            if bbo:
                self.events.put(bbo)
        except Exception as error:
            log.error('Could not parse a quote: %s.', error)

    def _on_fills(self, message: Any) -> None:
        '''Websocket callback: queue new fills of our market. The history snapshot is skipped.'''

        try:
            if message['data'].get('isSnapshot'):
                return
            for fill in parse_fills(message['data']['fills'], self.coin):
                self.events.put(fill)
        except Exception as error:
            log.error('Could not parse fills: %s.', error)
