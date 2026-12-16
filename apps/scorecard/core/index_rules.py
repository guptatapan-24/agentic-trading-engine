"""Rules of the passive NIFTY weekly indices (the benchmark notebook's INDEX_RULES). No imports: read by the settings
defaults without loading pandas. The iron condor is Quantsapp's published "2% OTM, 150-point wings" construction
without its take-profit and stop, so the index can be checked against that backtest."""

DEFAULT_RULES = {
    "iron_condor": {"short_otm_pct": 0.020, "wing_pts": 150},
    "iron_butterfly": {"short_otm_pct": 0.000, "wing_pts": 300},
    "put_credit_spread": {"short_otm_pct": 0.015, "wing_pts": 200},
    "call_credit_spread": {"short_otm_pct": 0.015, "wing_pts": 200},
    "short_strangle": {"short_otm_pct": 0.020, "wing_pts": 0},
    "short_straddle": {"short_otm_pct": 0.000, "wing_pts": 0},
}
