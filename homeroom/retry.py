"""Retries with capped exponential backoff, shared by the Duolingo calls, the Microsoft fetch, and the Gmail login."""

import random
import time

from lookout import joblog

log = joblog.get(__name__)


class KidError(Exception):
    """One kid's data couldn't be fetched. `token` means the Keychain token is missing or was rejected."""

    def __init__(self, message, token=False):
        super().__init__(message)
        self.token = token


class Transient(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def with_retries(call, what, *, attempts=4, sleep=time.sleep, jitter=random.random):
    """call() with capped exponential backoff and jitter on Transient, honoring its retry_after. Logs a recovery."""
    for attempt in range(1, attempts + 1):
        try:
            result = call()
        except Transient as err:
            if attempt == attempts:
                raise KidError(f"{what} failed after {attempts} tries ({err})") from err
            delay = err.retry_after if err.retry_after is not None else min(30, 2 ** attempt) * (0.5 + jitter())
            log.warning(f"{what}: {err}; retrying in {delay:.0f} s ({attempt}/{attempts})")
            sleep(min(delay, 60))
        else:
            if attempt > 1:
                log.info(f"{what} recovered on try {attempt}")
            return result
