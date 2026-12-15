from django.urls import path

from . import views

urlpatterns = [
    path("instances/<int:instance_id>/runs/", views.instance_runs),
    path("instances/<int:instance_id>/defaults/", views.instance_defaults),
    path("instances/<int:instance_id>/nightly/", views.instance_nightly),
    path("runs/<int:run_id>/", views.run_detail),
    path("runs/<int:run_id>/trades/", views.run_trades),
    path("runs/<int:run_id>/equity/", views.run_equity),
    path("runs/<int:run_id>/live-comparison/", views.run_live_comparison),
]
