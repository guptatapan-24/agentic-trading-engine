from django.urls import path

from . import views, views_reviews

urlpatterns = [
    path("health/", views.health),
    path("episodes/", views.episodes),
    path("episodes/<int:episode_id>/", views.episodes),
    path("episodes/<int:episode_id>/review/", views_reviews.episode_review),
    path("episodes/<int:episode_id>/review/rerun/", views_reviews.episode_review_rerun),
    path("reviews/", views_reviews.reviews),
    path("reviews/<int:review_id>/feedback/", views_reviews.review_feedback),
    path("suggestions/", views_reviews.suggestions),
    path("suggestions/<int:suggestion_id>/<str:action>/", views_reviews.suggestion_action),
]
