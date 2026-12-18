import itertools
from decimal import Decimal

from hl_executor.config import Config, ExecutionSettings
from hl_executor.executor import ExecutionRequest, ExecutionResult, ExecutionStatus, Executor
from hl_executor.market import MarketSpec
from hl_executor.models import Bbo, Fill, OrderResult, OrderStatus, Side


SPEC = MarketSpec(coin='BTC', asset_id=0, sz_decimals=5)
CONFIG = Config(
    network='testnet',
    coin='BTC',
    account_address_env='UNUSED',
    api_private_key_env='UNUSED',
    execution=ExecutionSettings(
        max_duration_s=120.0,
        reprice_interval_s=20.0,
        max_chase_bps=Decimal('3'),
        ioc_slippage_bps=Decimal('5'),
        max_order_usd=Decimal('100'),
    ),
)
SIZE = Decimal('0.0002')  # About 20 USD at 100000.
TIDS = itertools.count(1)


def make_bbo(bid: str, ask: str) -> Bbo:
    '''Quote with a size of 1 on both sides.'''

    return Bbo(bid_px=Decimal(bid), bid_sz=Decimal(1), ask_px=Decimal(ask), ask_sz=Decimal(1))


def make_fill(size: str, price: str = '100000', crossed: bool = False) -> Fill:
    '''Fill with a unique trade id and a small fee.'''

    return Fill(tid=next(TIDS), oid=1, price=Decimal(price), size=Decimal(size), fee=Decimal('0.01'), crossed=crossed)


class FakeClock:
    def __init__(self) -> None:

        self.now = 0.0

    def __call__(self) -> float:

        return self.now


class FakeClient:
    '''Exchange stand-in: delivers scripted events on a fake clock and records every call.'''

    def __init__(self) -> None:

        self.spec = SPEC
        self.clock = FakeClock()
        self.pending: list[tuple[float, Bbo | Fill]] = []
        self.calls: list[tuple] = []
        self.alo_results: list[OrderResult] = []
        self.cancel_results: list[bool] = []
        self.ioc_result: OrderResult | None = None
        self.modify_error: Exception | None = None
        self.modify_result: OrderResult | None = None
        self.start_error: Exception | None = None
        self.place_error: Exception | None = None
        self.started = False
        self.stopped = False
        self._next_oid = 1

    def schedule(self, at: float, event: Bbo | Fill) -> None:
        '''Deliver the event at the given time.'''

        self.pending.append((at, event))
        self.pending.sort(key=lambda item: item[0])

    def calls_named(self, name: str) -> list[tuple]:
        '''All recorded calls of one method.'''

        return [call for call in self.calls if call[0] == name]

    def start(self) -> None:

        if self.start_error:
            raise self.start_error
        self.started = True

    def stop(self) -> None:

        self.stopped = True

    def next_event(self, timeout_s: float) -> Bbo | Fill | None:

        limit = self.clock.now + timeout_s
        if self.pending and self.pending[0][0] <= limit:
            at, event = self.pending.pop(0)
            self.clock.now = max(self.clock.now, at)
            return event
        self.clock.now = limit
        return None

    def place_alo(self, side: Side, size: Decimal, price: Decimal) -> OrderResult:

        self.calls.append(('place_alo', side, size, price))
        if self.place_error:
            raise self.place_error
        if self.alo_results:
            return self.alo_results.pop(0)
        return self._resting()

    def modify_alo(self, oid: int, side: Side, size: Decimal, price: Decimal) -> OrderResult:

        self.calls.append(('modify_alo', oid, side, size, price))
        if self.modify_error:
            raise self.modify_error
        return self.modify_result or self._resting()

    def cancel(self, oid: int) -> bool:

        self.calls.append(('cancel', oid))
        return self.cancel_results.pop(0) if self.cancel_results else True

    def place_ioc(self, side: Side, size: Decimal, price: Decimal) -> OrderResult:

        self.calls.append(('place_ioc', side, size, price))
        if self.ioc_result:
            return self.ioc_result
        self.schedule(self.clock.now, make_fill(str(size), str(price), crossed=True))
        return OrderResult(OrderStatus.FILLED, oid=99, filled_size=size)

    def _resting(self) -> OrderResult:

        self._next_oid += 1
        return OrderResult(OrderStatus.RESTING, oid=self._next_oid)


def run_execution(client: FakeClient, side: Side = Side.BUY, size: str | Decimal = SIZE) -> ExecutionResult:
    '''Run one execution on the fake client.'''

    executor = Executor(CONFIG, client, clock=client.clock)
    return executor.execute(ExecutionRequest(side=side, size=size))


def make_client(*events: tuple[float, Bbo | Fill]) -> FakeClient:
    '''Fake client with the first quote at time zero plus the given events.'''

    client = FakeClient()
    client.schedule(0.0, make_bbo('100000', '100001'))
    for at, event in events:
        client.schedule(at, event)
    return client


class TestMakerFill:
    def test_full_fill_as_maker(self) -> None:

        client = make_client((5.0, make_fill('0.0002')))
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert result.filled_size == SIZE
        assert result.avg_price == Decimal('100000')
        assert result.maker_share == Decimal(1)
        assert result.fee_usd == Decimal('0.01')
        assert client.calls_named('place_alo') == [('place_alo', Side.BUY, SIZE, Decimal('100000'))]
        assert client.calls_named('place_ioc') == []
        assert client.calls_named('cancel') == []

    def test_buy_at_bid_beats_the_arrival_mid(self) -> None:

        result = run_execution(make_client((5.0, make_fill('0.0002'))))

        # Bought at 100000 while the mid was 100000.5.
        assert result.slippage_bps < 0

    def test_two_partial_fills(self) -> None:

        client = make_client((5.0, make_fill('0.0001')), (10.0, make_fill('0.0001', price='100002')))
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert result.filled_size == SIZE
        assert result.avg_price == Decimal('100001')

    def test_duplicate_fill_is_counted_once(self) -> None:

        fill = make_fill('0.0002')
        result = run_execution(make_client((5.0, fill), (5.5, fill)))

        assert result.filled_size == SIZE

    def test_client_is_started_and_stopped(self) -> None:

        client = make_client((5.0, make_fill('0.0002')))
        run_execution(client)

        assert client.started and client.stopped

    def test_dust_left_is_cancelled_and_counts_as_filled(self) -> None:

        client = make_client((5.0, make_fill('0.00019')))
        result = run_execution(client)

        # 0.00001 left is worth about 1 USD, below the 10 USD minimum.
        assert result.status is ExecutionStatus.FILLED
        assert 'left unfilled' in result.note
        assert len(client.calls_named('cancel')) == 1
        assert client.calls_named('place_ioc') == []


class TestRepricing:
    def test_follows_the_bid_up_after_the_interval(self) -> None:

        client = make_client((25.0, make_bbo('100001', '100002')), (30.0, make_fill('0.0002', price='100001')))
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert client.calls_named('modify_alo') == [('modify_alo', 2, Side.BUY, SIZE, Decimal('100001'))]

    def test_waits_for_the_interval_before_moving(self) -> None:

        client = make_client((5.0, make_bbo('100001', '100002')), (10.0, make_fill('0.0002')))
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert client.calls_named('modify_alo') == []

    def test_stays_when_the_bid_drops(self) -> None:

        client = make_client((25.0, make_bbo('99990', '99991')), (30.0, make_fill('0.0002')))
        run_execution(client)

        assert client.calls_named('modify_alo') == []

    def test_modifies_only_the_remaining_size(self) -> None:

        client = make_client(
            (5.0, make_fill('0.0001')),
            (25.0, make_bbo('100001', '100002')),
            (30.0, make_fill('0.0001', price='100001')),
        )
        run_execution(client)

        assert client.calls_named('modify_alo')[0][3] == Decimal('0.0001')

    def test_sell_side_follows_the_ask_down(self) -> None:

        client = make_client((25.0, make_bbo('99999', '100000')), (30.0, make_fill('0.0002', price='100000')))
        result = run_execution(client, side=Side.SELL)

        assert result.status is ExecutionStatus.FILLED
        assert client.calls_named('place_alo')[0][3] == Decimal('100001')
        assert client.calls_named('modify_alo')[0][4] == Decimal('100000')

    def test_failed_modify_keeps_waiting(self) -> None:

        client = make_client((25.0, make_bbo('100001', '100002')), (30.0, make_fill('0.0002')))
        client.modify_result = OrderResult(OrderStatus.REJECTED, error='Order not found.')
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert len(client.calls_named('modify_alo')) == 1


class TestTaking:
    def test_chase_limit_triggers_an_immediate_take(self) -> None:

        client = make_client((3.0, make_bbo('100100', '100101')))
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert len(client.calls_named('cancel')) == 1
        # 100101 plus 5 bps is 100151.05, rounded up to the 1 USD tick.
        assert client.calls_named('place_ioc') == [('place_ioc', Side.BUY, SIZE, Decimal('100152'))]
        assert result.maker_share == Decimal(0)

    def test_deadline_takes_the_whole_size(self) -> None:

        client = make_client()
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert result.duration_s >= 120
        assert client.calls_named('place_ioc')[0][2] == SIZE

    def test_deadline_takes_only_the_remainder(self) -> None:

        client = make_client((10.0, make_fill('0.0001')))
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert client.calls_named('place_ioc')[0][2] == Decimal('0.0001')
        assert result.maker_share == Decimal('0.5')

    def test_sell_ioc_price_is_rounded_down(self) -> None:

        client = FakeClient()
        client.schedule(0.0, make_bbo('100003', '100004'))
        run_execution(client, side=Side.SELL)

        # 100003 minus 5 bps is 99952.9985, rounded down to the 1 USD tick.
        assert client.calls_named('place_ioc')[0][3] == Decimal('99952')

    def test_unfilled_ioc_gives_a_partial_result(self) -> None:

        client = make_client()
        client.ioc_result = OrderResult(OrderStatus.REJECTED, error='Could not immediately match.')
        result = run_execution(client)

        assert result.status is ExecutionStatus.PARTIAL
        assert result.filled_size == 0
        assert 'was not filled' in result.note


class TestRaces:
    def test_order_filled_while_cancelling(self) -> None:

        client = make_client((120.5, make_fill('0.0002')))
        client.cancel_results = [False]
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        assert client.calls_named('place_ioc') == []

    def test_unknown_fill_state_fails_without_taking(self) -> None:

        client = make_client()
        client.cancel_results = [False]
        result = run_execution(client)

        assert result.status is ExecutionStatus.UNKNOWN
        assert 'unknown' in result.note
        assert 'Check the position' in result.note
        assert client.calls_named('place_ioc') == []


class TestPostOnlyRejection:
    def test_retries_with_a_fresh_quote(self) -> None:

        client = make_client((0.2, make_bbo('100001', '100002')), (5.0, make_fill('0.0002', price='100001')))
        client.alo_results = [OrderResult(OrderStatus.REJECTED, error='Post only order would have crossed.', would_cross=True)]
        result = run_execution(client)

        assert result.status is ExecutionStatus.FILLED
        prices = [call[3] for call in client.calls_named('place_alo')]
        assert prices == [Decimal('100000'), Decimal('100001')]

    def test_other_rejection_fails(self) -> None:

        client = make_client()
        client.alo_results = [OrderResult(OrderStatus.REJECTED, error='Insufficient margin.')]
        result = run_execution(client)

        assert result.status is ExecutionStatus.FAILED
        assert 'Insufficient margin' in result.note


class TestValidationAndFailures:
    def test_size_with_extra_decimals_is_rejected_before_any_order(self) -> None:

        client = make_client()
        result = run_execution(client, size='0.000123456')

        assert result.status is ExecutionStatus.FAILED
        assert 'too many decimals' in result.note
        assert client.calls_named('place_alo') == []

    def test_order_below_minimum_value_is_rejected(self) -> None:

        client = make_client()
        result = run_execution(client, size='0.00001')

        assert result.status is ExecutionStatus.FAILED
        assert 'below the minimum' in result.note
        assert client.calls_named('place_alo') == []

    def test_order_above_the_cap_is_rejected(self) -> None:

        client = make_client()
        result = run_execution(client, size='0.002')

        assert result.status is ExecutionStatus.FAILED
        assert 'safety cap' in result.note

    def test_no_market_data_fails(self) -> None:

        client = FakeClient()
        result = run_execution(client)

        assert result.status is ExecutionStatus.FAILED
        assert 'No market data' in result.note
        assert client.stopped

    def test_unexpected_error_cancels_the_leftover_order(self) -> None:

        client = make_client((25.0, make_bbo('100001', '100002')))
        client.modify_error = RuntimeError('Network is down.')
        result = run_execution(client)

        # An order was already on the book, so we cannot be sure about the state.
        assert result.status is ExecutionStatus.UNKNOWN
        assert 'Network is down' in result.note
        assert len(client.calls_named('cancel')) == 1
        assert client.stopped

    def test_error_before_any_order_is_a_plain_failure(self) -> None:

        client = make_client()
        client.start_error = RuntimeError('Cannot connect.')
        result = run_execution(client)

        assert result.status is ExecutionStatus.FAILED
        assert client.calls_named('place_alo') == []

    def test_error_while_placing_the_first_order_is_unknown(self) -> None:

        client = make_client()
        client.place_error = TimeoutError('No answer.')
        result = run_execution(client)

        # The request may have reached the exchange, so the order might exist.
        assert result.status is ExecutionStatus.UNKNOWN

    def test_summary_shows_absolute_and_percent_filled(self) -> None:

        result = run_execution(make_client((5.0, make_fill('0.0002'))))

        assert result.filled_pct == Decimal(1)
        assert result.summary().startswith('FILLED 0.0002 of 0.0002 BTC (100.0%) at 100000')

    def test_summary_drops_trailing_zeros_of_summed_fills(self) -> None:

        client = make_client((5.0, make_fill('0.00014')), (6.0, make_fill('0.00006')))
        result = run_execution(client)

        # 0.00014 + 0.00006 sums to Decimal('0.00020'), which should print as 0.0002.
        assert result.summary().startswith('FILLED 0.0002 of 0.0002 BTC')

    def test_summary_percent_with_dust_left(self) -> None:

        result = run_execution(make_client((5.0, make_fill('0.00019'))))

        assert result.filled_pct == Decimal('0.95')
        assert 'BTC (95.0%)' in result.summary()
