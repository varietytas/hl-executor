'''The execution state machine: rest as a maker, follow the market, take the remainder at the deadline.'''

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import Enum
from typing import Protocol

from hl_executor.config import Config
from hl_executor.logging_setup import log_ok
from hl_executor.market import (
    MarketSpec,
    OrderValidationError,
    is_dust,
    round_price,
    validate_order_value,
    validate_size,
)
from hl_executor.models import Bbo, Fill, OrderResult, OrderStatus, Side


log = logging.getLogger('executor')

BPS = Decimal(10000)
BBO_WAIT_S = 10.0  # How long to wait for the first market data.
POLL_S = 1.0  # Longest pause between two checks of the clock while resting.
SETTLE_S = 1.0  # Time to catch fills that were still in flight when we cancelled.
FILLS_TIMEOUT_S = 3.0  # Time to wait for fills the exchange has already reported.


class ExecutionError(Exception):
    '''A known failure, reported in the result instead of crashing the caller.'''


class UnknownStateError(ExecutionError):
    '''A failure after which we cannot tell what was executed on the exchange.'''


class State(Enum):
    START = 'START'
    RESTING = 'RESTING'
    TAKING = 'TAKING'
    DONE = 'DONE'
    FAILED = 'FAILED'


class ExecutionStatus(Enum):
    # Executed in full, up to what the exchange lets us trade (a leftover below the minimum order value is allowed).
    FILLED = 'FILLED'
    # Finished in a controlled way but not everything was executed, the leftover is known.
    PARTIAL = 'PARTIAL'
    # Stopped and nothing is left in doubt, for example a rejected order. Retrying is safe.
    FAILED = 'FAILED'
    # Stopped and the real state is uncertain. Check the position on the exchange before retrying.
    UNKNOWN = 'UNKNOWN'


class ExchangeClient(Protocol):
    '''Everything the executor needs from the exchange. Implemented by client.py and by fakes in tests.'''

    spec: MarketSpec

    def start(self) -> None:
        '''Open the market data and fill streams.'''

    def stop(self) -> None:
        '''Close the streams.'''

    def next_event(self, timeout_s: float) -> Bbo | Fill | None:
        '''Return the next stream event or None if nothing arrived within the timeout.'''

    def place_alo(self, side: Side, size: Decimal, price: Decimal) -> OrderResult:
        '''Place a post-only order.'''

    def modify_alo(self, oid: int, side: Side, size: Decimal, price: Decimal) -> OrderResult:
        '''Change price and size of a resting post-only order. The order id may change.'''

    def cancel(self, oid: int) -> bool:
        '''Cancel an order. False means it could not be cancelled, which normally means it was filled.'''

    def place_ioc(self, side: Side, size: Decimal, price: Decimal) -> OrderResult:
        '''Place an immediate-or-cancel order.'''


@dataclass(frozen=True)
class ExecutionRequest:
    side: Side
    size: str | int | Decimal  # In contracts. Floats are rejected.


@dataclass(frozen=True)
class ExecutionResult:
    status: ExecutionStatus
    side: Side
    coin: str
    requested_size: Decimal
    filled_size: Decimal
    avg_price: Decimal | None
    arrival_mid: Decimal | None
    slippage_bps: Decimal | None  # Positive means we paid more (buy) or received less (sell) than the arrival mid.
    maker_share: Decimal | None  # Share of the filled size executed as maker, from 0 to 1.
    fee_usd: Decimal  # Negative means a rebate.
    duration_s: float
    note: str | None = None  # Why the order failed or was not filled completely.

    @property
    def filled_pct(self) -> Decimal:
        '''Share of the requested size that was filled, from 0 to 1.'''

        return self.filled_size / self.requested_size if self.requested_size else Decimal(0)

    def summary(self) -> str:
        '''One readable line describing the execution.'''

        reason = f' {self.note}' if self.note else ''
        if self.filled_size == 0:
            return f'{self.status.value} with no fills, {self.duration_s:.0f} seconds.{reason}'
        return (
            f'{self.status.value} {self.filled_size.normalize():f} of {self.requested_size.normalize():f} '
            f'{self.coin} ({self.filled_pct:.1%}) '
            f'at {self.avg_price:.8g}, '
            f'slippage {self.slippage_bps:.1f} bps, maker share {self.maker_share:.0%}, '
            f'fee {self.fee_usd:.4f} USD, {self.duration_s:.0f} seconds.{reason}'
        )


@dataclass
class _Run:
    '''Mutable state of one execution.'''

    request: ExecutionRequest
    started_at: float
    deadline: float
    size: Decimal = Decimal(0)
    state: State = State.START
    arrival_mid: Decimal | None = None
    last_bbo: Bbo | None = None
    oid: int | None = None  # Id of our resting order, None when nothing is resting.
    our_price: Decimal | None = None
    last_placed_at: float = 0.0
    fills: list[Fill] = field(default_factory=list)
    seen_fill_ids: set[int] = field(default_factory=set)
    order_sent: bool = False  # Set before the first request that can create an order.
    unknown: bool = False  # Set when the real state on the exchange is uncertain.
    error: str | None = None

    @property
    def filled(self) -> Decimal:
        '''Total size filled so far.'''

        return sum((fill.size for fill in self.fills), Decimal(0))

    @property
    def remaining(self) -> Decimal:
        '''Size still to be executed.'''

        return self.size - self.filled


class Executor:
    def __init__(self, config: Config, client: ExchangeClient, clock: Callable[[], float] = time.monotonic) -> None:

        self.settings = config.execution
        self.coin = config.coin
        self.client = client
        self.clock = clock

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        '''Execute the request and return the result. Known failures are returned, not raised.'''

        started_at = self.clock()
        run = _Run(request=request, started_at=started_at, deadline=started_at + self.settings.max_duration_s)
        try:
            self.client.start()
            self._run(run)
        except UnknownStateError as error:
            self._fail(run, str(error), unknown=True)
        except (OrderValidationError, ExecutionError) as error:
            self._fail(run, str(error))
        except Exception as error:
            log.exception('Unexpected error.')
            # After an order request went out, any error leaves us not knowing what happened.
            self._fail(run, f'Unexpected error: {error}', unknown=run.order_sent)
        finally:
            self._cleanup(run)

        result = self._build_result(run)
        if result.status is ExecutionStatus.FILLED:
            log_ok(log, 'Done: %s', result.summary())
        elif result.status is ExecutionStatus.PARTIAL:
            log.warning('Done: %s', result.summary())
        else:
            log.error('Done: %s', result.summary())
        return result

    def _run(self, run: _Run) -> None:
        '''Validate the request, place the maker order and drive the state machine to its end.'''

        spec = self.client.spec
        if spec.is_delisted:
            raise ExecutionError(f'Market {spec.coin} is delisted.')
        run.size = validate_size(run.request.size, spec)

        bbo = self._wait_for_bbo(run, BBO_WAIT_S)
        if bbo is None:
            raise ExecutionError('No market data received.')
        run.arrival_mid = bbo.mid
        validate_order_value(run.size, run.arrival_mid, self.settings.max_order_usd)
        log.info('Arrival bid %s, ask %s, mid %s.', bbo.bid_px, bbo.ask_px, bbo.mid)

        self._place_first_order(run, bbo)
        if run.state is State.RESTING:
            self._follow_market(run)
        if run.state is State.TAKING:
            self._take_remainder(run)

    def _place_first_order(self, run: _Run, bbo: Bbo) -> None:
        '''Place the post-only order, retrying with a fresh quote if it would have crossed the spread.'''

        side = run.request.side
        while True:
            price = bbo.passive_price(side)
            run.order_sent = True
            result = self.client.place_alo(side, run.size, price)
            if result.status is OrderStatus.RESTING:
                run.oid = result.oid
                run.our_price = price
                run.last_placed_at = self.clock()
                log_ok(log, 'Order resting at %s, size %s.', price, run.size)
                self._set_state(run, State.RESTING, 'Maker order placed.')
                return
            if not result.would_cross:
                raise ExecutionError(f'Order rejected: {result.error}')

            if self.clock() >= run.deadline:
                self._set_state(run, State.TAKING, 'Could not place a post-only order before the deadline.')
                return
            log.warning('Post-only order would cross the spread, retrying with a fresh quote.')
            bbo = self._wait_for_bbo(run, POLL_S) or run.last_bbo

    def _follow_market(self, run: _Run) -> None:
        '''Wait for fills and move the order when the market runs away, until done or the deadline.'''

        while run.state is State.RESTING:
            now = self.clock()
            if now >= run.deadline:
                self._set_state(run, State.TAKING, 'Deadline reached.')
                return

            event = self.client.next_event(min(POLL_S, run.deadline - now))
            self._handle_event(run, event)
            if isinstance(event, Fill) and self._is_complete(run):
                if run.remaining <= 0:
                    run.oid = None  # Fully filled, nothing to cancel.
                else:
                    self._cancel_resting(run)  # Only dust is left on the book.
                self._set_state(run, State.DONE, 'Order filled.')
            elif isinstance(event, Bbo):
                self._reprice_if_needed(run, event)

    def _reprice_if_needed(self, run: _Run, bbo: Bbo) -> None:
        '''Move the order to the new best price if the market left it behind, or give up on waiting.'''

        side = run.request.side
        best = bbo.passive_price(side)
        if (best - run.our_price) * side.sign <= 0:
            return  # We are already at the best price, keep the place in the queue.

        chase_limit = run.arrival_mid * (1 + side.sign * self.settings.max_chase_bps / BPS)
        if (best - chase_limit) * side.sign > 0:
            self._set_state(run, State.TAKING, f'Best price {best} is beyond the chase limit {chase_limit:.4f}.')
            return

        if self.clock() - run.last_placed_at < self.settings.reprice_interval_s:
            return

        # Mark the attempt even if it fails, so a failing modify is not retried on every quote.
        run.last_placed_at = self.clock()
        result = self.client.modify_alo(run.oid, side, run.remaining, best)
        if result.status is OrderStatus.RESTING:
            if result.oid != run.oid:
                log.info('Order id changed from %s to %s.', run.oid, result.oid)
            run.oid = result.oid
            run.our_price = best
            log.info('Order moved to %s.', best)
        else:
            log.warning('Reprice rejected: %s.', result.error)

    def _take_remainder(self, run: _Run) -> None:
        '''Cancel the resting order and take what is left with one IOC order.'''

        self._cancel_resting(run)
        remaining = run.remaining
        if remaining <= 0 or is_dust(remaining, run.arrival_mid):
            self._set_state(run, State.DONE, 'Nothing left to take.')
            return

        side = run.request.side
        price = self._ioc_price(side, run.last_bbo)
        log.info('Taking %s with an IOC order, limit price %s.', remaining, price)
        run.order_sent = True
        result = self.client.place_ioc(side, remaining, price)
        if result.filled_size > 0:
            if not self._wait_for_filled(run, run.filled + result.filled_size, FILLS_TIMEOUT_S):
                raise UnknownStateError('IOC fills were reported by the exchange but not received.')
        else:
            log.warning('IOC order did not fill: %s.', result.error)
        self._set_state(run, State.DONE, 'IOC order finished.')

    def _ioc_price(self, side: Side, bbo: Bbo) -> Decimal:
        '''Limit price of the IOC order: the opposite best price pushed by the slippage allowance.'''

        raw = bbo.aggressive_price(side) * (1 + side.sign * self.settings.ioc_slippage_bps / BPS)
        # Round away from the market so the allowance is never cut.
        rounding = ROUND_CEILING if side is Side.BUY else ROUND_FLOOR
        return round_price(raw, self.client.spec.sz_decimals, rounding)

    def _cancel_resting(self, run: _Run) -> None:
        '''Cancel our resting order, if any, and make sure all its fills are accounted for.'''

        if run.oid is None:
            return
        oid, run.oid = run.oid, None
        if self.client.cancel(oid):
            self._wait_for(run, SETTLE_S)
        elif not self._wait_for_filled(run, run.size, FILLS_TIMEOUT_S):
            # A resting order that is gone but not cancelled by us was filled completely.
            raise UnknownStateError('The order is gone but its fills were not received, the fill state is unknown.')

    def _is_complete(self, run: _Run) -> bool:
        '''True when nothing worth executing is left.'''

        return run.remaining <= 0 or is_dust(run.remaining, run.our_price)

    def _handle_event(self, run: _Run, event: Bbo | Fill | None) -> None:
        '''Record a stream event.'''

        if isinstance(event, Bbo):
            run.last_bbo = event
        elif isinstance(event, Fill) and event.tid not in run.seen_fill_ids:
            run.seen_fill_ids.add(event.tid)
            run.fills.append(event)
            role = 'taker' if event.crossed else 'maker'
            log.info('Fill: %s at %s as %s.', event.size, event.price, role)

    def _wait_for_bbo(self, run: _Run, timeout_s: float) -> Bbo | None:
        '''Process events until a quote arrives or the timeout passes.'''

        end = self.clock() + timeout_s
        while self.clock() < end:
            event = self.client.next_event(end - self.clock())
            self._handle_event(run, event)
            if isinstance(event, Bbo):
                return event
        return None

    def _wait_for(self, run: _Run, duration_s: float) -> None:
        '''Process events for a fixed time.'''

        end = self.clock() + duration_s
        while self.clock() < end:
            self._handle_event(run, self.client.next_event(end - self.clock()))

    def _wait_for_filled(self, run: _Run, target: Decimal, timeout_s: float) -> bool:
        '''Process events until the filled size reaches the target. False on timeout.'''

        end = self.clock() + timeout_s
        while run.filled < target:
            if self.clock() >= end:
                return False
            self._handle_event(run, self.client.next_event(end - self.clock()))
        return True

    def _set_state(self, run: _Run, new_state: State, reason: str) -> None:
        '''Switch the state and log the transition.'''

        log.info('State change: %s -> %s. %s', run.state.value, new_state.value, reason)
        run.state = new_state

    def _fail(self, run: _Run, message: str, unknown: bool = False) -> None:
        '''Mark the execution as failed, with unknown=True when the exchange state is uncertain.'''

        run.error = message
        run.unknown = unknown
        log.error('%s', message)
        if run.state is not State.FAILED:
            self._set_state(run, State.FAILED, 'Execution stopped.')

    def _cleanup(self, run: _Run) -> None:
        '''Leave no order on the book and close the streams, whatever happened.'''

        if run.oid is not None:
            try:
                self.client.cancel(run.oid)
                log.info('Cancelled the leftover order.')
            except Exception as error:
                log.error('Could not cancel the leftover order %s: %s.', run.oid, error)
            run.oid = None
        try:
            self.client.stop()
        except Exception as error:
            log.error('Could not stop the client: %s.', error)

    def _build_result(self, run: _Run) -> ExecutionResult:
        '''Summarize the fills into the final result.'''

        side = run.request.side
        filled = run.filled
        avg_price = maker_share = slippage_bps = None
        if filled > 0:
            avg_price = sum((fill.price * fill.size for fill in run.fills), Decimal(0)) / filled
            maker_size = sum((fill.size for fill in run.fills if not fill.crossed), Decimal(0))
            maker_share = maker_size / filled
            if run.arrival_mid:
                slippage_bps = side.sign * (avg_price - run.arrival_mid) / run.arrival_mid * BPS

        note = run.error
        if run.state is State.FAILED and run.unknown:
            status = ExecutionStatus.UNKNOWN
            note = f'{note} Check the position on the exchange.'
        elif run.state is State.FAILED:
            status = ExecutionStatus.FAILED
        elif run.remaining <= 0:
            status = ExecutionStatus.FILLED
        elif is_dust(run.remaining, run.arrival_mid):
            # Too small to place or take, but the caller should still see how much is missing.
            status = ExecutionStatus.FILLED
            note = f'{run.remaining} of {run.size} was left unfilled, below the minimum order value.'
        else:
            status = ExecutionStatus.PARTIAL
            note = note or f'{run.remaining} of {run.size} was not filled.'

        return ExecutionResult(
            status=status,
            side=side,
            coin=self.coin,
            requested_size=run.size,
            filled_size=filled,
            avg_price=avg_price,
            arrival_mid=run.arrival_mid,
            slippage_bps=slippage_bps,
            maker_share=maker_share,
            fee_usd=sum((fill.fee for fill in run.fills), Decimal(0)),
            duration_s=self.clock() - run.started_at,
            note=note,
        )
