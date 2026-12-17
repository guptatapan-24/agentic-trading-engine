"""Strategy Scorecard storage (sc_* tables) and the shared NSE trading calendar (spec section 9).

An "instance" is identified by a stable key: `legacy:<StrategyInstance id>` for the terminal's strategy instances and
`engine:<strategy id>` for the 14 Strategy Engine strategies. No foreign keys into engine tables.
"""
from django.db import models


class NseTradingDay(models.Model):
    """Shared NSE calendar (spec 4.1). Sources: IBKR trading hours, the NSE holiday list stored by the terminal's
    calendar feed (Finnhub, exchange NS), NSE_TRADING_HOLIDAYS, and manual admin edits."""
    date = models.DateField(unique=True)
    is_trading_day = models.BooleanField()
    session_open = models.TimeField(null=True, blank=True)
    session_close = models.TimeField(null=True, blank=True)
    kind = models.CharField(max_length=12, default="NORMAL")       # NORMAL / HOLIDAY / WEEKEND / SPECIAL
    name = models.CharField(max_length=160, blank=True)
    source = models.CharField(max_length=60)
    conflict = models.CharField(max_length=300, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=120, blank=True)

    class Meta:
        db_table = "nse_trading_calendar"


class ScCapitalHistory(models.Model):
    instance_key = models.CharField(max_length=60, db_index=True)
    effective_from = models.DateField()
    capital = models.DecimalField(max_digits=24, decimal_places=4)
    currency = models.CharField(max_length=8, blank=True)
    source = models.CharField(max_length=40)                       # CONFIGURED / ALLOCATED_CAPITAL / ENGINE_BUDGET
    set_by = models.CharField(max_length=120, blank=True)
    set_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sc_capital_history"
        constraints = [models.UniqueConstraint(fields=["instance_key", "effective_from"], name="sc_capital_unique_day")]


class ScPnlSnapshot(models.Model):
    instance_key = models.CharField(max_length=60)
    mode = models.CharField(max_length=8)
    ts = models.DateTimeField()
    session_date = models.DateField()
    currency = models.CharField(max_length=8, blank=True)
    running_pnl = models.FloatField()
    realised_gross = models.FloatField()
    realised_net = models.FloatField()
    unrealised = models.FloatField()
    commissions_cum = models.FloatField()
    fills_cum = models.IntegerField()
    open_positions = models.IntegerField()
    mark_source = models.CharField(max_length=24)                  # BID_ASK / ENGINE_MARK / SETTLEMENT / NONE
    mark_quality = models.CharField(max_length=12)                 # FRESH / STALE / NO_POSITION
    quote_age_max_s = models.FloatField(null=True)
    is_close = models.BooleanField(default=False)
    detail = models.JSONField(default=dict)

    class Meta:
        db_table = "sc_pnl_snapshots"
        indexes = [models.Index(fields=["instance_key", "mode", "ts"], name="sc_snap_instance_ts_idx"),
                   models.Index(fields=["session_date", "is_close"], name="sc_snap_close_idx")]


class ScSettlement(models.Model):
    """Expiry of an option leg that was still held: settled at intrinsic value from the underlying's close (3.1)."""
    instance_key = models.CharField(max_length=60)
    instrument_id = models.BigIntegerField()
    symbol = models.CharField(max_length=80)
    expiry = models.DateField()
    quantity = models.FloatField()
    settlement_price = models.FloatField()
    underlying_close = models.FloatField()
    source = models.CharField(max_length=60)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sc_settlements"
        constraints = [models.UniqueConstraint(fields=["instance_key", "instrument_id", "expiry"], name="sc_settlement_unique")]


class ScRun(models.Model):
    run_id = models.CharField(max_length=40, unique=True)
    as_of = models.DateField(db_index=True)
    trigger = models.CharField(max_length=20)
    settings = models.JSONField(default=dict)
    status = models.CharField(max_length=16)                       # RUNNING / COMPLETED / FAILED / SUPERSEDED
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    error = models.TextField(blank=True)
    actor = models.CharField(max_length=120, blank=True)

    class Meta:
        db_table = "sc_runs"


class ScResult(models.Model):
    run = models.ForeignKey(ScRun, on_delete=models.CASCADE, related_name="results")
    instance_key = models.CharField(max_length=60)
    name = models.CharField(max_length=160)
    kind = models.CharField(max_length=60)
    mode = models.CharField(max_length=8)
    currency = models.CharField(max_length=8, blank=True)
    data_tier = models.IntegerField(null=True)
    trade_source = models.CharField(max_length=60, blank=True)
    capital = models.FloatField(null=True)
    period = models.JSONField(default=dict)
    trades = models.JSONField(default=dict)
    drawdown_dates = models.JSONField(default=dict)
    measures = models.JSONField(default=dict)
    data_quality = models.JSONField(default=dict)
    notes = models.JSONField(default=list)
    error = models.TextField(blank=True)

    class Meta:
        db_table = "sc_results"
        indexes = [models.Index(fields=["instance_key", "mode"], name="sc_result_instance_idx")]


class ScTrade(models.Model):
    run = models.ForeignKey(ScRun, on_delete=models.CASCADE, related_name="trades")
    instance_key = models.CharField(max_length=60)
    mode = models.CharField(max_length=8)
    position_id = models.CharField(max_length=60, blank=True)
    entry_time = models.DateTimeField(null=True)
    exit_time = models.DateTimeField(null=True)
    structure = models.CharField(max_length=120, blank=True)
    legs = models.JSONField(default=list)
    status = models.CharField(max_length=10)
    pnl_gross = models.FloatField(null=True)
    fees = models.FloatField(null=True)
    pnl_net = models.FloatField(null=True)
    days_held = models.FloatField(null=True)
    credit = models.FloatField(null=True)
    exit_reason = models.CharField(max_length=300, blank=True)
    unrealised_at_last_mark = models.FloatField(null=True)
    source = models.CharField(max_length=40)
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        db_table = "sc_trades"


class ScDailyEquity(models.Model):
    run = models.ForeignKey(ScRun, on_delete=models.CASCADE, related_name="equity")
    instance_key = models.CharField(max_length=60)
    mode = models.CharField(max_length=8)
    date = models.DateField()
    pnl = models.FloatField()
    capital = models.FloatField(null=True)
    equity = models.FloatField(null=True)
    nav = models.FloatField(null=True)
    daily_return = models.FloatField(null=True)
    carried_forward = models.BooleanField(default=False)
    mark_source = models.CharField(max_length=24, blank=True)

    class Meta:
        db_table = "sc_daily_equity"


class ScSetting(models.Model):
    key = models.CharField(max_length=60, unique=True)
    value = models.JSONField()
    updated_by = models.CharField(max_length=120, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sc_settings"


class ScSettingAudit(models.Model):
    key = models.CharField(max_length=60)
    old_value = models.JSONField(null=True)
    new_value = models.JSONField(null=True)
    actor = models.CharField(max_length=120, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sc_settings_audit"


class ScIdempotentRequest(models.Model):
    key = models.CharField(max_length=200, unique=True)
    request_hash = models.CharField(max_length=64)
    status_code = models.IntegerField(default=0)
    response = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sc_idempotent_requests"


class ScBenchmarkClose(models.Model):
    """Daily closes of the benchmark index (NIFTY 50 price index) as served by a broker gateway session. Read-only
    input to the weekly CAGR / alpha page (docs/scorecard/WEEKLY_CAGR_ALPHA.md); never estimated or filled in."""
    symbol = models.CharField(max_length=24)
    date = models.DateField()
    close = models.FloatField()
    source = models.CharField(max_length=80)
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sc_benchmark_closes"
        constraints = [models.UniqueConstraint(fields=["symbol", "date"], name="sc_benchmark_close_unique")]


class ScBenchmarkSync(models.Model):
    """One attempt to fetch NIFTY 50 closes (button or beat), so the Weekly CAGR page can say what happened instead of
    silently showing nothing. Status RUNNING while the worker waits on the gateway, then OK or FAILED."""
    trigger = models.CharField(max_length=20, default="manual")
    status = models.CharField(max_length=10, default="RUNNING")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    stored = models.IntegerField(default=0)
    source = models.CharField(max_length=80, blank=True)
    first_date = models.DateField(null=True)
    last_date = models.DateField(null=True)
    error = models.TextField(blank=True)

    class Meta:
        db_table = "sc_benchmark_syncs"


# ------------------------------------------------------------------------------------------- notebook benchmarks
# docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8: passive NIFTY weekly indices built from NSE's public F&O bhavcopy, and
# published peer figures entered by staff. Information only: nothing here feeds scoring or execution.
class ScBhavDay(models.Model):
    """One NSE F&O bhavcopy day: OK (rows stored), NOT_YET (not published yet, asked again) or MISSING (final)."""
    underlying = models.CharField(max_length=16, default="NIFTY")
    date = models.DateField()
    status = models.CharField(max_length=10)
    rows = models.IntegerField(default=0)
    source = models.CharField(max_length=80, blank=True)
    attempts = models.IntegerField(default=0)
    error = models.CharField(max_length=300, blank=True)
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sc_bhav_days"
        constraints = [models.UniqueConstraint(fields=["underlying", "date"], name="sc_bhav_day_unique")]


class ScOptionBhav(models.Model):
    """End-of-day option prices from the bhavcopy, trimmed to the nearest expiries near the money."""
    underlying = models.CharField(max_length=16)
    date = models.DateField()
    expiry = models.DateField()
    strike = models.FloatField()
    right = models.CharField(max_length=2)                         # CE / PE
    close = models.FloatField()
    settle = models.FloatField()
    volume = models.FloatField(default=0)
    underlying_close = models.FloatField()
    lot_size = models.IntegerField()

    class Meta:
        db_table = "sc_option_bhav"
        constraints = [models.UniqueConstraint(fields=["underlying", "date", "expiry", "strike", "right"],
                                               name="sc_option_bhav_unique")]
        indexes = [models.Index(fields=["underlying", "date"], name="sc_option_bhav_day_idx")]


class ScPassiveIndexDay(models.Model):
    key = models.CharField(max_length=24)                          # iron_condor ... / mix
    date = models.DateField()
    equity = models.FloatField()
    capital = models.FloatField()
    built_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sc_passive_index_days"
        constraints = [models.UniqueConstraint(fields=["key", "date"], name="sc_passive_index_day_unique")]


class ScPassiveIndexTrade(models.Model):
    key = models.CharField(max_length=24)
    opened = models.DateField()
    expiry = models.DateField()
    legs = models.JSONField(default=list)                          # [[right, strike, signed lots], ...]
    lot_size = models.IntegerField()
    spot_open = models.FloatField()
    spot_expiry = models.FloatField(null=True)
    settle_source = models.CharField(max_length=40, blank=True)
    credit = models.FloatField()
    charges = models.FloatField()
    net_pnl = models.FloatField(null=True)
    status = models.CharField(max_length=8)                        # open / settled

    class Meta:
        db_table = "sc_passive_index_trades"
        indexes = [models.Index(fields=["key", "opened"], name="sc_passive_trade_idx")]


class ScPeer(models.Model):
    """A published peer figure (backtest, fund index or live provider): read from its source page once a day
    (fetch = scrape), from a series feed (csv_url / json_url) or entered by staff (manual)."""
    peer_id = models.CharField(max_length=80, unique=True)
    enabled = models.BooleanField(default=True)
    provider = models.CharField(max_length=80)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=120, blank=True)
    structure = models.CharField(max_length=40, blank=True)        # iron_condor ... / aggregate / index
    underlying = models.CharField(max_length=40, blank=True)
    data_kind = models.CharField(max_length=12)                    # live / paper / backtest / aggregate / index
    verification = models.CharField(max_length=40, blank=True)
    source = models.CharField(max_length=300, blank=True)
    source_url = models.CharField(max_length=400, blank=True)
    as_of = models.DateField(null=True, blank=True)
    checked_on = models.DateField(null=True, blank=True)
    review_days = models.IntegerField(default=30)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    cagr = models.FloatField(null=True, blank=True)
    max_dd = models.FloatField(null=True, blank=True)
    sharpe = models.FloatField(null=True, blank=True)
    calmar = models.FloatField(null=True, blank=True)
    alpha_annual = models.FloatField(null=True, blank=True)
    beta = models.FloatField(null=True, blank=True)
    pnl_inr = models.FloatField(null=True, blank=True)
    pnl_inr_after_costs = models.FloatField(null=True, blank=True)
    max_dd_inr = models.FloatField(null=True, blank=True)
    trades = models.IntegerField(null=True, blank=True)
    win_rate = models.FloatField(null=True, blank=True)
    profit_factor = models.FloatField(null=True, blank=True)
    lots = models.FloatField(null=True, blank=True)
    ytd_return = models.FloatField(null=True, blank=True)
    ytd_year = models.IntegerField(null=True, blank=True)
    worst_year = models.FloatField(null=True, blank=True)
    holding = models.CharField(max_length=20, blank=True)          # Positional / Intraday
    expiry_cycle = models.CharField(max_length=10, blank=True)     # weekly / monthly
    capital_basis = models.CharField(max_length=300, blank=True)
    net_of_costs = models.CharField(max_length=200, blank=True)
    notes = models.TextField(blank=True)
    # Daily refresh (section 8.6): manual / scrape (the source page) / csv_url / json_url (a series feed at fetch_url)
    fetch = models.CharField(max_length=12, default="manual")
    fetch_url = models.CharField(max_length=400, blank=True)
    yearly_returns = models.JSONField(null=True, blank=True)       # ThetaRules: {"2020": 0.148, ..., "2026 YTD": -0.016}
    last_changed = models.DateField(null=True, blank=True)
    scrape_status = models.CharField(max_length=200, blank=True)   # ok / partial / failed: <reason>
    updated_by = models.CharField(max_length=120, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sc_peers"


class ScPeerHistory(models.Model):
    """Every peer figure read or entered, by day (the notebook's peer_history.csv)."""
    peer_id = models.CharField(max_length=80, db_index=True)
    checked = models.DateField()
    field = models.CharField(max_length=40)
    value = models.FloatField()
    source = models.CharField(max_length=20)                       # scrape / staff / feed
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sc_peer_history"
        indexes = [models.Index(fields=["peer_id", "checked"])]


class ScPeerSeries(models.Model):
    """A peer's own NAV or return series (weekly or daily); its CAGR, drawdown, Calmar, Sharpe, alpha and beta are then
    recomputed with the Scorecard formulas instead of the reported figures."""
    peer_id = models.CharField(max_length=80)
    date = models.DateField()
    nav = models.FloatField(null=True, blank=True)
    ret = models.FloatField(null=True, blank=True)
    source = models.CharField(max_length=80, blank=True)

    class Meta:
        db_table = "sc_peer_series"
        unique_together = [("peer_id", "date")]


class ScBenchmarkRefresh(models.Model):
    """One daily refresh of the published peers, NIFTY TRI and peer feeds (shown on the Weekly CAGR page)."""
    trigger = models.CharField(max_length=20)
    day = models.DateField(null=True, blank=True)                   # IST date the refresh is for (once a day)
    status = models.CharField(max_length=10, default="RUNNING")     # RUNNING / OK / PARTIAL / FAILED
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    summary = models.JSONField(default=dict)
    error = models.TextField(blank=True)

    class Meta:
        db_table = "sc_benchmark_refreshes"
