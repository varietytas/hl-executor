'''Small data types shared by the executor, the exchange client and the tests.'''

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class Side(Enum):
    BUY = 'buy'
    SELL = 'sell'

    @property
    def sign(self) -> int:
        '''+1 for buy and -1 for sell, so price comparisons can be written once for both sides.'''

        return 1 if self is Side.BUY else -1


@dataclass(frozen=True)
class Bbo:
    '''Best bid and offer.'''

    bid_px: Decimal
    bid_sz: Decimal
    ask_px: Decimal
    ask_sz: Decimal
    time_ms: int = 0

    @property
    def mid(self) -> Decimal:
        '''Middle between the best bid and the best ask.'''

        return (self.bid_px + self.ask_px) / 2

    def passive_price(self, side: Side) -> Decimal:
        '''Price where a resting order of this side joins the book: the bid for buy, the ask for sell.'''

        return self.bid_px if side is Side.BUY else self.ask_px

    def aggressive_price(self, side: Side) -> Decimal:
        '''Price an order of this side would take: the ask for buy, the bid for sell.'''

        return self.ask_px if side is Side.BUY else self.bid_px


@dataclass(frozen=True)
class Fill:
    '''One execution of our order.'''

    tid: int
    oid: int
    price: Decimal
    size: Decimal
    fee: Decimal  # In USD, negative means a rebate.
    crossed: bool  # True when we were the taker.
    time_ms: int = 0


class OrderStatus(Enum):
    RESTING = 'resting'
    FILLED = 'filled'
    REJECTED = 'rejected'


@dataclass(frozen=True)
class OrderResult:
    '''Exchange answer to a place or modify request.'''

    status: OrderStatus
    oid: int | None = None
    filled_size: Decimal = Decimal(0)
    error: str | None = None
    would_cross: bool = False  # A post-only order was rejected because it would have matched.
