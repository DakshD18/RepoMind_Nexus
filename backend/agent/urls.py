"""
URL Configuration for the RepoMind Agent App (Phase 5).
"""

from django.urls import path
from .views import (
    RepositoryInvestigateView,
    RepositoryPRReviewView,
    RepositoryPRReviewResumeView,
)

urlpatterns = [
    path('<int:pk>/investigate/', RepositoryInvestigateView.as_view(), name='repository-investigate'),
    path('<int:pk>/pr-review/', RepositoryPRReviewView.as_view(), name='repository-pr-review'),
    path('<int:pk>/pr-review/resume/', RepositoryPRReviewResumeView.as_view(), name='repository-pr-review-resume'),
]

