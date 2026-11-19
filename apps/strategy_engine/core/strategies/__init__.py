"""The 14 strategies. The RPS Options Auto Selector is evaluated last because it consumes its peers' candidates."""
from .allocation import FixedWeightRebalance
from .base import FAMILIES, REGIMES, STRATEGY_MATRIX, EvalContext, Opportunity, Strategy, regime_fit
from .futures import DonchianBreakout, RSIMeanReversion, SMACrossover, VolTargetMomentum
from .options import (CalendarCall, CallCreditSpread, CashSecuredPut, DeltaPutCreditSpread, IronButterfly, IronCondor,
                      LongATMStraddle, PutCreditSpread)
from .selector import RPSAutoSelector

STRATEGIES = [RPSAutoSelector(), PutCreditSpread(), CallCreditSpread(), DeltaPutCreditSpread(), IronCondor(), IronButterfly(),
              CashSecuredPut(), CalendarCall(), LongATMStraddle(), DonchianBreakout(), SMACrossover(), RSIMeanReversion(),
              VolTargetMomentum(), FixedWeightRebalance()]
STRATEGY_BY_ID = {s.sid: s for s in STRATEGIES}
assert len(STRATEGIES) == 14

# Option strategies whose positions are credit structures handled by the existing exit gate.
SELECTOR_PEERS = ("put_credit_spread", "call_credit_spread", "iron_condor", "iron_butterfly", "calendar_call")

__all__ = ["FAMILIES", "REGIMES", "STRATEGY_MATRIX", "STRATEGIES", "STRATEGY_BY_ID", "SELECTOR_PEERS", "EvalContext",
           "Opportunity", "Strategy", "regime_fit"]
