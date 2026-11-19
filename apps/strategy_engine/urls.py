from django.urls import path

from . import views

urlpatterns = [
    path("status/", views.status),
    path("regime/", views.regime),
    path("strategies/", views.strategies),
    path("opportunities/", views.opportunities),
    path("execution/", views.execution),
    path("portfolio/", views.portfolio),
    path("config/", views.config_view),
    path("run/", views.run),
    path("sessions/", views.sessions),
    path("evaluate/", views.evaluate),
    path("cycle/", views.cycle),
    path("ibkr/connect/", views.ibkr_connect),
    path("control/kill-switch/", views.kill_switch),
    path("control/pause-exits/", views.pause_exits),
    path("control/strategy/", views.strategy_mode),
    path("control/execution-mode/", views.execution_mode),
    path("control/rollout-stage/", views.rollout_stage),
    path("control/scheduler/", views.scheduler),
    path("control/cancel-all/", views.cancel_all),
    path("control/flatten/", views.flatten),
]
