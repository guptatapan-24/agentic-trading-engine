from django.urls import path

from . import views, views_learning, views_live, views_reviews

urlpatterns = [
    path("health/", views.health),
    path("episodes/", views.episodes),
    path("episodes/<int:episode_id>/", views.episodes),
    path("episodes/<int:episode_id>/review/", views_reviews.episode_review),
    path("episodes/<int:episode_id>/review/rerun/", views_reviews.episode_review_rerun),
    path("episodes/<int:episode_id>/live/", views_live.episode_live),
    path("episodes/<int:episode_id>/live-commentary/", views_live.live_commentary),
    path("episodes/<int:episode_id>/report/", views_live.episode_report),
    path("live/open-episodes/", views_live.open_episodes),
    path("live/alerts/", views_live.alerts),
    path("learning-feed/", views_learning.learning_feed),
    path("lessons/", views_learning.lessons),
    path("lessons/<int:lesson_id>/", views_learning.lessons),
    path("performance/", views_learning.performance),
    path("calibration/", views_learning.calibration),
    path("digest/", views_learning.digest),
    path("reviews/", views_reviews.reviews),
    path("reviews/<int:review_id>/feedback/", views_reviews.review_feedback),
    path("suggestions/", views_reviews.suggestions),
    path("suggestions/<int:suggestion_id>/<str:action>/", views_reviews.suggestion_action),
]
