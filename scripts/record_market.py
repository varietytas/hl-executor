'''
Record raw l2Book, bbo and trades of one Hyperliquid market into daily JSONL files.

Public data only, no keys needed.
Each line looks like: {'t': <local receive time in ns>, 'msg': <raw websocket message>}.

Usage:
    python scripts/record_market.py --coin xyz:BRENTOIL --out data/raw --minutes 10
'''

import argparse
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

import websocket


URLS = {
    'mainnet': 'wss://api.hyperliquid.xyz/ws',
    'testnet': 'wss://api.hyperliquid-testnet.xyz/ws',
}
SUBSCRIPTIONS = ('l2Book', 'bbo', 'trades')

PING_EVERY_S = 30
STALE_AFTER_S = 60
LOG_EVERY_N_MESSAGES = 1000

# Custom level between INFO and WARNING, so successful events are easy to spot.
OK_LEVEL = 25
logging.addLevelName(OK_LEVEL, 'OK')

log = logging.getLogger('recorder')


class Recorder:
    def __init__(self, network: str, coin: str, out_dir: Path, duration_s: float | None = None) -> None:

        self.url = URLS[network]
        self.coin = coin
        self.out_dir = out_dir
        self.deadline = time.monotonic() + duration_s if duration_s else None

        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.current_day: str | None = None
        self.current_file: IO[str] | None = None
        self.last_message_at = time.monotonic()
        self.messages_written = 0

    def get_file(self) -> IO[str]:
        '''Return the file for today (UTC), rotating it at midnight.'''

        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        if today != self.current_day:
            if self.current_file:
                self.current_file.close()
            file_name = f'{today}_{self.coin.replace(":", "_")}.jsonl'
            self.current_file = open(self.out_dir / file_name, 'a', buffering=1)
            self.current_day = today
            log.log(OK_LEVEL, 'Writing to %s.', self.current_file.name)
        return self.current_file

    def on_open(self, ws: websocket.WebSocketApp) -> None:
        '''Subscribe to all channels and start the keep-alive thread.'''

        log.log(OK_LEVEL, 'Connected to %s.', self.url)
        self.last_message_at = time.monotonic()
        for channel in SUBSCRIPTIONS:
            subscription = {'type': channel, 'coin': self.coin}
            ws.send(json.dumps({'method': 'subscribe', 'subscription': subscription}))
        threading.Thread(target=self.keep_alive, args=(ws,), daemon=True).start()

    def keep_alive(self, ws: websocket.WebSocketApp) -> None:
        '''Ping the server and drop the connection if no data arrives for too long.'''

        while ws.keep_running:
            time.sleep(PING_EVERY_S)
            if self.deadline and time.monotonic() > self.deadline:
                ws.close()
                return
            try:
                ws.send(json.dumps({'method': 'ping'}))
            except Exception:
                return
            if time.monotonic() - self.last_message_at > STALE_AFTER_S:
                log.warning('No data for %d seconds, reconnecting.', STALE_AFTER_S)
                ws.close()
                return

    def on_message(self, ws: websocket.WebSocketApp, raw_message: str) -> None:
        '''Append one received message to the daily file.'''

        self.last_message_at = time.monotonic()
        record = {'t': time.time_ns(), 'msg': json.loads(raw_message)}
        self.get_file().write(json.dumps(record, separators=(',', ':')) + '\n')

        self.messages_written += 1
        if self.messages_written % LOG_EVERY_N_MESSAGES == 0:
            log.info('Messages written: %d.', self.messages_written)

        if self.deadline and time.monotonic() > self.deadline:
            ws.close()

    def run_forever(self) -> None:
        '''Keep a websocket connection alive until the deadline (or forever).'''

        backoff_s = 1
        while not self.is_finished():
            app = websocket.WebSocketApp(
                self.url,
                on_open=self.on_open,
                on_message=self.on_message,
                on_error=lambda ws, error: log.error('Websocket error: %s.', error),
            )
            started_at = time.monotonic()
            app.run_forever()
            if self.is_finished():
                break

            # Reset the backoff after a healthy session, grow it after quick failures.
            backoff_s = 1 if time.monotonic() - started_at > 60 else min(backoff_s * 2, 30)
            log.warning('Disconnected, reconnecting in %d seconds.', backoff_s)
            time.sleep(backoff_s)

        log.log(OK_LEVEL, 'Recording finished, %d messages written.', self.messages_written)

    def is_finished(self) -> bool:
        '''True once the optional recording deadline has passed.'''

        return self.deadline is not None and time.monotonic() > self.deadline


def main() -> None:
    '''Parse arguments and start recording.'''

    parser = argparse.ArgumentParser()
    parser.add_argument('--network', choices=URLS, default='mainnet')
    parser.add_argument('--coin', default='xyz:BRENTOIL')
    parser.add_argument('--out', type=Path, default=Path('data/raw'))
    parser.add_argument('--minutes', type=float, default=None, help='Stop after this many minutes.')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%d.%m.%Y %H:%M:%S',
    )

    duration_s = args.minutes * 60 if args.minutes else None
    Recorder(args.network, args.coin, args.out, duration_s).run_forever()


if __name__ == '__main__':
    main()
