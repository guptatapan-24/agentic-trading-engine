from django.urls import path

from . import views

urlpatterns = [
    path("", views.agents),
    path("health/", views.health),
    path("attention/", views.attention),
    path("stop-all/", views.stop_all),
    path("runs/", views.runs),
    path("runs/<int:run_id>/", views.runs),
    path("actions/", views.actions),
    path("actions/<int:action_id>/", views.actions),
    path("actions/<int:action_id>/approve/", views.decide_action, {"decision": "approve"}),
    path("actions/<int:action_id>/reject/", views.decide_action, {"decision": "reject"}),
    path("actions/<int:action_id>/outcome/", views.relabel_outcome),
    path("situations/", views.situations),
    path("messages/", views.messages),
    path("reports/", views.reports),
    path("memory/", views.memory),
    path("<str:name>/control/", views.control),
]
