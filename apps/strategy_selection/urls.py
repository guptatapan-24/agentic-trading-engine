from django.urls import path

from . import views

urlpatterns = [
    path("meta/", views.meta),
    path("runs/", views.runs),
    path("runs/latest/", views.latest),
    path("runs/<int:run_id>/", views.run_detail),
    path("runs/<int:run_id>/reevaluate/", views.reevaluate),
    path("evaluate/", views.evaluate),
    path("shadow/", views.shadow),
]
