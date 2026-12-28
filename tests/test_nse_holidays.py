"""One NSE holiday list: every consumer reads it through config.nse_holidays (audit B1, C2)."""

from datetime import date

import pytest

from config import nse_holidays

XMAS = date(2026, 12, 25)


def test_parse_skips_blanks_and_bad_dates():
    assert nse_holidays.parse(["2026-12-25", " 2027-01-26 ", "", "junk"]) == {XMAS, date(2027, 1, 26)}
    assert nse_holidays.parse("2026-12-25;2027-01-26\n") == {XMAS, date(2027, 1, 26)}


def test_every_consumer_sees_the_setting(settings):
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25"]
    from apps.scorecard.calendar_service import Calendar
    from apps.strategies.option_analytics.gate_runtime import nse_calendar

    assert XMAS in nse_calendar().holidays
    assert not Calendar(rows=[]).is_trading_day(XMAS)
    env_value = ",".join(str(d) for d in sorted(nse_holidays.configured()))
    assert env_value == "2026-12-25"


def test_option_gate_has_no_private_holiday_dates(settings):
    settings.NSE_TRADING_HOLIDAYS = ["2026-12-25"]
    from apps.strategies.option_analytics.gate_runtime import nse_calendar
    assert nse_calendar().holidays == {XMAS}


def test_warning_when_current_year_has_no_holidays():
    warnings = nse_holidays.warnings(date(2027, 3, 1), holidays={XMAS})
    assert [w["code"] for w in warnings] == ["NSE_HOLIDAYS_MISSING_CURRENT_YEAR"]


def test_warning_in_december_when_next_year_has_none():
    assert [w["code"] for w in nse_holidays.warnings(date(2026, 12, 16), holidays={XMAS})] == ["NSE_HOLIDAYS_MISSING_NEXT_YEAR"]
    assert nse_holidays.warnings(date(2026, 11, 30), holidays={XMAS}) == []
    assert nse_holidays.warnings(date(2026, 12, 16), holidays={XMAS, date(2027, 1, 26)}) == []


@pytest.mark.django_db
def test_readiness_reports_the_warning_without_blocking(settings):
    settings.NSE_TRADING_HOLIDAYS = []
    from apps.execution.readiness import collect_execution_readiness
    result = collect_execution_readiness(http_get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no flink")))
    assert "NSE_HOLIDAYS_MISSING_CURRENT_YEAR" in {w["code"] for w in result["warnings"]}
    assert "NSE_HOLIDAYS_MISSING_CURRENT_YEAR" not in {b["code"] for b in result["blockers"]}


def test_env_example_lists_every_2026_nse_holiday():
    """.env.example is the deployed config: it must hold the full 2026 list (25 Dec was missing before)."""
    from pathlib import Path
    line = next(l for l in (Path(__file__).parent.parent / ".env.example").read_text().splitlines()
                if l.startswith("NSE_TRADING_HOLIDAYS="))
    days = nse_holidays.parse(line.split("=", 1)[1])
    assert XMAS in days and date(2026, 1, 26) in days and date(2026, 11, 24) in days
    assert len([d for d in days if d.year == 2026]) == 16


# NSE's holiday feed (nseindia.in /api/holiday-master?type=trading&year=2027, read 28 Dec 2026): CM and FO lists agree.
NSE_2027 = {date(2027, 1, 26), date(2027, 3, 10), date(2027, 3, 22), date(2027, 3, 26), date(2027, 4, 14),
            date(2027, 4, 15), date(2027, 4, 19), date(2027, 5, 17), date(2027, 6, 16), date(2027, 10, 29)}


def _env_example_days():
    from pathlib import Path
    line = next(l for l in (Path(__file__).parent.parent / ".env.example").read_text().splitlines()
                if l.startswith("NSE_TRADING_HOLIDAYS="))
    return nse_holidays.parse(line.split("=", 1)[1])


def test_env_example_lists_every_2027_nse_holiday():
    days = _env_example_days()
    assert {d for d in days if d.year == 2027} == NSE_2027
    assert nse_holidays.warnings(date(2026, 12, 28), holidays=days) == []


def test_simulator_stack_has_the_same_holidays_as_env_example():
    import re
    from pathlib import Path
    text = (Path(__file__).parent.parent / "docker-compose.sim.yml").read_text()
    assert nse_holidays.parse(re.search(r'NSE_TRADING_HOLIDAYS: "([^"]+)"', text).group(1)) == _env_example_days()


def test_republic_day_2027_expiry_moves_to_monday(settings):
    """26 Jan 2027 is a holiday and a Tuesday, the usual NIFTY expiry day."""
    settings.NSE_TRADING_HOLIDAYS = sorted(d.isoformat() for d in _env_example_days())
    from apps.strategies.option_analytics.gate_runtime import nse_calendar
    assert nse_calendar().weekly_expiry(date(2027, 1, 26)) == date(2027, 1, 25)
