"""LIVE executor placeholder: real Kite orders arrive in phase 4 (zerodha.md section 9).

Selected when FINFLOCK_MODE=live so a live session can never fall back to
simulated fills. Every trading method refuses.
"""

from .executor import Executor

NOT_YET = "LIVE executor arrives in phase 4"


class KiteLiveExecutor(Executor):
    def __init__(self, *args, **kwargs):
        pass

    def place(self, order):
        raise NotImplementedError(NOT_YET)

    def modify(self, payload):
        raise NotImplementedError(NOT_YET)

    def cancel(self, payload):
        raise NotImplementedError(NOT_YET)

    def on_market_update(self, quotes):
        raise NotImplementedError(NOT_YET)

    def periodic(self, now):
        raise NotImplementedError(NOT_YET)

    def snapshot(self):
        raise NotImplementedError(NOT_YET)

    def drain_events(self):
        raise NotImplementedError(NOT_YET)

    def what_if(self, legs):
        raise NotImplementedError(NOT_YET)
