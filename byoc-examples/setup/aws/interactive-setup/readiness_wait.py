"""Bounded polling for already-authorized read-only readiness probes.

The probe must honor the supplied request timeout. This module does not catch
arbitrary exceptions, retry mutations, or start background work.
"""
from dataclasses import dataclass
from enum import Enum
import math
import sys
import time
from typing import Any, Optional


class State(Enum):
    READY = 'ready'
    PENDING = 'pending'
    RETRYABLE = 'retryable'
    FAILED = 'failed'
    UNKNOWN = 'unknown'
    TIMED_OUT = 'timed_out'
    CANCELLED = 'cancelled'


@dataclass(frozen=True)
class Policy:
    seconds: float
    interval: float
    request_timeout: float

    def __post_init__(self):
        if not all(math.isfinite(v) and v > 0 for v in
                   (self.seconds, self.interval, self.request_timeout)):
            raise ValueError('Wait limits must be positive and finite')


@dataclass(frozen=True)
class Observation:
    state: State
    value: Any = None

    def __post_init__(self):
        if self.state not in (State.READY, State.PENDING, State.RETRYABLE, State.FAILED, State.UNKNOWN):
            raise ValueError('Invalid probe state')


@dataclass(frozen=True)
class Progress:
    # Intentionally no probe payload, resource ID, command or exception.
    state: State
    attempts: int
    elapsed: float
    remaining: float


@dataclass(frozen=True)
class Result:
    state: State
    last: Optional[Observation]
    attempts: int


class DeadlineReached(Exception):
    pass


@dataclass(frozen=True)
class Budget:
    deadline: float
    limit: float
    clock: Any

    def timeout(self):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise DeadlineReached()
        return min(self.limit, remaining)


def stderr_progress(label, progress):
    """Safe concise progress for standalone helpers whose stdout is a receipt."""
    if progress.attempts == 1 or progress.state not in (State.PENDING, State.RETRYABLE):
        print(f'{label}: {progress.state.value}; checks={progress.attempts}; '
              f'elapsed={progress.elapsed:.1f}s; remaining={progress.remaining:.1f}s', file=sys.stderr)


def wait(probe, policy, *, clock=None, sleep=None, cancelled=None, on_progress=None, deadline=None):
    """Observe until ready, terminal, cancelled, or the shared deadline expires.

    A compound probe obtains a fresh Budget.timeout() before each request.
    KeyboardInterrupt deliberately propagates to existing CLI cancellation and
    cleanup paths. An explicit cancellation predicate is checked between reads.
    """
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    cancelled = cancelled or (lambda: False)
    started = clock()
    deadline = min(deadline, started + policy.seconds) if deadline is not None else started + policy.seconds
    budget = Budget(deadline, policy.request_timeout, clock)
    attempts = 0
    last = None

    def progress(state):
        now = clock()
        if on_progress:
            on_progress(Progress(state, attempts, max(0, now - started), max(0, deadline - now)))

    def finish(state):
        progress(state)
        return Result(state, last, attempts)

    while True:
        if cancelled():
            return finish(State.CANCELLED)
        if clock() >= deadline:
            return finish(State.TIMED_OUT)
        attempts += 1
        try:
            last = probe(budget)
        except DeadlineReached:
            return finish(State.TIMED_OUT)
        if not isinstance(last, Observation):
            raise TypeError('Expected a readiness observation')
        if cancelled():
            return finish(State.CANCELLED)
        if last.state in (State.FAILED, State.UNKNOWN):
            return finish(last.state)
        if clock() >= deadline:
            return finish(State.TIMED_OUT)
        if last.state not in (State.PENDING, State.RETRYABLE):
            return finish(last.state)
        progress(last.state)
        remaining = deadline - clock()
        if remaining > 0:
            sleep(min(policy.interval, remaining))
