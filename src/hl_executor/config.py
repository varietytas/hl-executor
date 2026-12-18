'''Loading and validating the YAML config.'''

import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


class ConfigError(ValueError):
    '''The config file is missing a field or contains an invalid value.'''


@dataclass(frozen=True)
class ExecutionSettings:
    max_duration_s: float
    reprice_interval_s: float
    max_chase_bps: Decimal
    ioc_slippage_bps: Decimal
    max_order_usd: Decimal


@dataclass(frozen=True)
class Config:
    network: str
    coin: str
    account_address_env: str
    api_private_key_env: str
    execution: ExecutionSettings


def _get(section: Any, key: str, path: str) -> Any:
    '''Return section[key] or raise a readable error naming the full path.'''

    if not isinstance(section, dict) or key not in section:
        raise ConfigError(f'Missing field {path}.')
    return section[key]


def _get_positive(section: Any, key: str, section_name: str) -> int | float:
    '''Return a positive number from the section or raise.'''

    value = _get(section, key, f'{section_name}.{key}')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError(f'Field {section_name}.{key} must be a positive number, got {value!r}.')
    return value


def load_config(path: str | Path) -> Config:
    '''Read the YAML file and return a validated config.'''

    with open(Path(path)) as file:
        raw = yaml.safe_load(file)

    network = _get(raw, 'network', 'network')
    if network != 'testnet':
        raise ConfigError('Only testnet is supported in version 0.1.')

    execution = _get(raw, 'execution', 'execution')
    # Going through str keeps 3.1 as Decimal('3.1') instead of a float artifact.
    settings = ExecutionSettings(
        max_duration_s=float(_get_positive(execution, 'max_duration_s', 'execution')),
        reprice_interval_s=float(_get_positive(execution, 'reprice_interval_s', 'execution')),
        max_chase_bps=Decimal(str(_get_positive(execution, 'max_chase_bps', 'execution'))),
        ioc_slippage_bps=Decimal(str(_get_positive(execution, 'ioc_slippage_bps', 'execution'))),
        max_order_usd=Decimal(str(_get_positive(execution, 'max_order_usd', 'execution'))),
    )

    credentials = _get(raw, 'credentials', 'credentials')
    return Config(
        network=network,
        coin=_get(_get(raw, 'market', 'market'), 'coin', 'market.coin'),
        account_address_env=_get(credentials, 'account_address_env', 'credentials.account_address_env'),
        api_private_key_env=_get(credentials, 'api_private_key_env', 'credentials.api_private_key_env'),
        execution=settings,
    )


def load_credentials(config: Config) -> tuple[str, str]:
    '''Read the account address and API key from environment variables (and .env). Values are never logged.'''

    load_dotenv()
    address = os.environ.get(config.account_address_env)
    private_key = os.environ.get(config.api_private_key_env)
    if not address or not private_key:
        raise ConfigError(
            f'Environment variables {config.account_address_env} and {config.api_private_key_env} must be set.'
        )
    return address, private_key
