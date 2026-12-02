"""Shared Telegram Bot API exception and identifier helpers.

Defined outside ``telegram.py`` so running ``python -m nanobot_agentbridge.telegram``
or ``runpy.run_module('nanobot_agentbridge.telegram', run_name='__main__')`` never
splits ``TelegramUnavailable`` / ``TelegramRejected`` into distinct ``__main__``
and ``nanobot_agentbridge.telegram`` class objects.
"""

from __future__ import annotations


def numeric(value) -> bool:
    return type(value) is int and 0 < value < 2**53


class TelegramUnavailable(RuntimeError):
    """The request or its acknowledgement failed. Never report the Bot API URL."""


class TelegramRejected(TelegramUnavailable):
    """An authenticated Bot API response explicitly refused this request."""

    def __init__(self, error_code, retry_after=None):
        super().__init__("Telegram rejected the request")
        self.error_code = error_code
        self.retry_after = retry_after
