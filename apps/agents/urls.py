from django.urls import path

from . import views

urlpatterns = [
    path("", views.agents),
    path("health/", views.health),
    path("runs/", views.runs),
    path("runs/<int:run_id>/", views.runs),
    path("actions/", views.actions),
    path("actions/<int:action_id>/", views.actions),
    path("actions/<int:action_id>/approve/", views.decide_action, {"decision": "approve"}),
    path("actions/<int:action_id>/reject/", views.decide_action, {"decision": "reject"}),
    path("situations/", views.situations),
    path("messages/", views.messages),
    path("<str:name>/control/", views.control),
]
