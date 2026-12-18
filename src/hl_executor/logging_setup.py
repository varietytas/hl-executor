'''Logging with readable level tags: [OK], [INFO], [WARNING], [ERROR].'''

import logging


# Custom level between INFO and WARNING, so successful events are easy to spot.
OK_LEVEL = 25
logging.addLevelName(OK_LEVEL, 'OK')


def setup_logging(level: int = logging.INFO) -> None:
    '''Configure the root logger with the project format.'''

    logging.basicConfig(
        level=level,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%d.%m.%Y %H:%M:%S',
    )


def log_ok(logger: logging.Logger, message: str, *args: object) -> None:
    '''Log a message with the custom OK level.'''

    logger.log(OK_LEVEL, message, *args)
