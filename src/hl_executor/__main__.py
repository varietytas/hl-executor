'''Run one execution from the command line.

Usage:
    python -m hl_executor --config config/testnet.yaml --side buy --size 0.0002
'''

import argparse
import sys

from hl_executor.client import HyperliquidClient
from hl_executor.config import load_config, load_credentials
from hl_executor.executor import ExecutionRequest, ExecutionStatus, Executor
from hl_executor.logging_setup import setup_logging
from hl_executor.models import Side


def main() -> int:
    '''Parse arguments, run one execution and return the process exit code.'''

    parser = argparse.ArgumentParser(description='Execute one order as a maker with an IOC fallback.')
    parser.add_argument('--config', default='config/testnet.yaml')
    parser.add_argument('--side', choices=[side.value for side in Side], required=True)
    parser.add_argument('--size', required=True, help='Size in contracts, for example 0.0002.')
    args = parser.parse_args()

    setup_logging()
    config = load_config(args.config)
    address, private_key = load_credentials(config)
    client = HyperliquidClient(config, address, private_key)

    result = Executor(config, client).execute(ExecutionRequest(side=Side(args.side), size=args.size))
    if result.status is ExecutionStatus.FILLED:
        return 0
    # A separate code for the case where the position must be checked by hand.
    return 2 if result.status is ExecutionStatus.UNKNOWN else 1


if __name__ == '__main__':
    sys.exit(main())
