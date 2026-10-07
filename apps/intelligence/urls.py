from django.urls import path

from . import views

urlpatterns = [
    path("health/", views.health),
    path("episodes/", views.episodes),
    path("episodes/<int:episode_id>/", views.episodes),
]
