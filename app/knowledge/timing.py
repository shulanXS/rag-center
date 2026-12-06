"""Request-local timings for the employee answer endpoint, in milliseconds."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

_active = ContextVar("knowledge_timings", default=None)


@contextmanager
def capture():
    metrics = {}
    token = _active.set((perf_counter(), metrics))
    try:
        yield metrics
    finally:
        _active.reset(token)


@contextmanager
def stage(name):
    current = _active.get()
    if current is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        metrics = current[1]
        metrics[name] = metrics.get(name, 0.0) + (perf_counter() - start) * 1000


def first_content():
    current = _active.get()
    if current and "first_content" not in current[1]:
        current[1]["first_content"] = (perf_counter() - current[0]) * 1000


def model_stats(packet):
    current = _active.get()
    if current is not None:
        for name, key in (("prefill", "prompt_eval_duration"), ("decode", "eval_duration")):
            if key in packet:
                current[1][name] = current[1].get(name, 0.0) + packet[key] / 1_000_000
