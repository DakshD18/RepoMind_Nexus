"""
URL Configuration for the RepoMind Agent App (Phase 5).
"""

from django.urls import path
from .views import RepositoryInvestigateView

urlpatterns = [
    path('<int:pk>/investigate/', RepositoryInvestigateView.as_view(), name='repository-investigate'),
]

