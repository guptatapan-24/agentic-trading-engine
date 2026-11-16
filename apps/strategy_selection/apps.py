from django.apps import AppConfig


class StrategySelectionConfig(AppConfig):
    """Strategy Selection board: regime-first, shadow-only trade selection. Read only over the engine; never
    in the order path; no signals or hooks into engine code."""

    name = "apps.strategy_selection"
    label = "strategy_selection"
    verbose_name = "Strategy Selection (shadow)"
