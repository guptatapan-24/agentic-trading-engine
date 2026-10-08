from django.urls import path

from . import views

urlpatterns = [
    path("status/", views.status),
    path("runs/", views.runs),
    path("runs/<int:run_id>/", views.run_detail),
    path("runner/heartbeat/", views.runner_heartbeat),
    path("runner/claim/", views.runner_claim),
    path("runner/runs/<int:run_id>/events/", views.runner_events),
    path("runner/runs/<int:run_id>/complete/", views.runner_complete),
]
