"""Positive-integer settings read from the environment."""

import logging
import os

logger = logging.getLogger(__name__)


def positive_int_env(name: str, default: int) -> int:
    """``name`` as a positive integer; the default, with a warning, if it is not one.

    A limit never ends up disabled by a typo, an empty value, zero or a negative.
    """
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        logger.warning("%s must be a positive integer, using %d", name, default)
        return default
    return value
