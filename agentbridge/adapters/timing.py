"""Invocation-local, metadata-only adapter timing; no URLs or business values."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps

_recorder = ContextVar("agentbridge_adapter_timing", default=None)


@contextmanager
def timing_scope(recorder):
    token = _recorder.set(recorder)
    try:
        yield
    finally:
        _recorder.reset(token)


def stage(name):
    recorder = _recorder.get()
    return recorder(name) if recorder else nullcontext()


def timed(name):
    def decorate(function):
        @wraps(function)
        def call(*args, **kwargs):
            with stage(name):
                return function(*args, **kwargs)
        return call
    return decorate
