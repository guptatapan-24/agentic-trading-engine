Responses of the Phase 2-8 backend (`apps/strategies/reporting.py`, branch `zerodha_backend`), produced by running its own
ledger / chart / pnl / detail code on the held-condor fixture of `tests/test_session_band.py` in the backend repo (a hold
row at 09:45, a hard-stop exit at 10:00 with four exit fills, daily bars). They are the backend's real output shape, not
market data: the prices, fills and P&L of the fixture mean nothing. `pnl.json` has its series and legs removed.
Regenerate when the backend ledger shape changes.
