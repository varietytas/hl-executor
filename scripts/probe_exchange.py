'''
Probe exchange answers that are hard to provoke in a normal run. Nothing placed here can fill.

1. A post-only buy at the best ask: the exchange must reject it because it would cross.
2. A cancel of an order id that does not exist: shows the answer for an order that is already gone.

Usage:
    python scripts/probe_exchange.py --config config/testnet.yaml
'''

import argparse
from decimal import Decimal

from hl_executor.client import HyperliquidClient
from hl_executor.config import load_config, load_credentials
from hl_executor.logging_setup import setup_logging
from hl_executor.models import OrderStatus, Side


def main() -> None:
    '''Run both probes and print what the exchange answered.'''

    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='config/testnet.yaml')
    parser.add_argument('--size', default='0.0002', help='Size in contracts, above the minimum order value.')
    args = parser.parse_args()

    setup_logging()
    config = load_config(args.config)
    address, private_key = load_credentials(config)
    client = HyperliquidClient(config, address, private_key)

    best_ask = Decimal(client.exchange.info.l2_snapshot(config.coin)['levels'][1][0]['px'])
    result = client.place_alo(Side.BUY, Decimal(args.size), best_ask)
    print(f'Post-only buy at the ask {best_ask}: {result}')
    if result.status is OrderStatus.RESTING:
        # The ask moved up while we were sending, so the order rested. Remove it.
        print(f'It rested instead, cancelled: {client.cancel(result.oid)}')

    print(f'Raw cancel answer for an unknown order id: {client.exchange.cancel(config.coin, 1)}')


if __name__ == '__main__':
    main()
