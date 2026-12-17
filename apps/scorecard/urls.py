from django.urls import path

from . import views

urlpatterns = [
    path("summary/", views.summary),
    path("instance/<str:key>/", views.instance),
    path("instance/<str:key>/trades/", views.instance_trades),
    path("instance/<str:key>/equity/", views.instance_equity),
    path("today/", views.today),
    path("runs/", views.runs),
    path("run/", views.run_now),
    path("settings/", views.settings_view),
    path("capital/", views.capital),
    path("calendar/", views.calendar),
    path("benchmark/summary/", views.benchmark_summary),
    path("benchmark/instance/<str:key>/", views.benchmark_instance),
    path("benchmark/sync/", views.benchmark_sync),
    path("benchmark/peers/", views.benchmark_peers),
    path("benchmark/peers/refresh/", views.benchmark_peers_refresh),
    path("benchmark/peers/history/", views.benchmark_peers_history),
    path("benchmark/peers/series/", views.benchmark_peers_series),
    path("benchmark/tri/", views.benchmark_tri),
    path("benchmark/indices/", views.benchmark_indices),
    path("benchmark/indices/sync/", views.benchmark_indices_sync),
    path("scorecard-json/", views.scorecard_json),  # notebook schema; paths ending .json are not routed
]
