"""
Phase 7A Tests — Celery Async Indexing Task, Redis Lock Fallback,
Status Polling Endpoint & transaction.on_commit Dispatch.
"""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from repositories.models import Repository
from repositories.tasks import index_repository_task


class CeleryAsyncIndexingTests(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(username="celery_owner", password="pw")
        self.user2 = User.objects.create_user(username="celery_other", password="pw")
        self.client = APIClient()

    def test_index_repository_task_idempotent_skips_ready_repo(self):
        repo = Repository.objects.create(
            user=self.user1,
            url="https://github.com/org/already-ready",
            owner="org",
            name="already-ready",
            status=Repository.Status.SUCCESS,
            is_indexed=True,
            index_status="indexed",
        )

        with patch("repositories.tasks.clone_repository") as mock_clone, \
             patch("repositories.tasks.index_repository") as mock_index:
            result = index_repository_task.apply(args=[repo.id]).get()

        self.assertEqual(result, {"status": "already_indexed", "repo_id": repo.id})
        mock_clone.assert_not_called()
        mock_index.assert_not_called()

    def test_index_repository_task_marks_failed_on_exception(self):
        repo = Repository.objects.create(
            user=self.user1,
            url="https://github.com/org/broken-repo",
            owner="org",
            name="broken-repo",
            status="indexing",
            is_indexed=False,
            index_status="indexing",
        )

        with patch("repositories.tasks._acquire_redis_lock", return_value=(True, None)), \
             patch("repositories.tasks.clone_repository", side_effect=RuntimeError("clone boom")):
            result = index_repository_task.apply(args=[repo.id]).get()

        repo.refresh_from_db()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["repo_id"], repo.id)
        self.assertEqual(repo.status, Repository.Status.FAILED)
        self.assertEqual(repo.index_status, "failed")
        self.assertFalse(repo.is_indexed)
        self.assertIn("clone boom", repo.error_message)
        self.assertIn("clone boom", repo.index_error)

    def test_repository_status_endpoint_enforces_tenant_isolation(self):
        repo = Repository.objects.create(
            user=self.user1,
            url="https://github.com/org/private-status",
            owner="org",
            name="private-status",
            status="indexing",
            error_message="",
            index_status="indexing",
            is_indexed=False,
        )
        url = f"/api/repositories/{repo.id}/status/"

        # Unauthenticated rejected
        unauth_resp = self.client.get(url)
        self.assertEqual(unauth_resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # Different user cannot read status
        self.client.force_authenticate(user=self.user2)
        other_resp = self.client.get(url)
        self.assertEqual(other_resp.status_code, status.HTTP_404_NOT_FOUND)

        # Owner receives expected payload
        self.client.force_authenticate(user=self.user1)
        owner_resp = self.client.get(url)
        self.assertEqual(owner_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(owner_resp.data["repo_id"], repo.id)
        self.assertEqual(owner_resp.data["status"], "indexing")
        self.assertEqual(owner_resp.data["error_message"], "")
        self.assertEqual(owner_resp.data["index_status"], "indexing")
        self.assertFalse(owner_resp.data["is_indexed"])

    @override_settings(USE_ASYNC_INDEXING=True)
    def test_async_ingestion_uses_transaction_on_commit(self):
        self.client.force_authenticate(user=self.user1)

        with patch("repositories.views.index_repository_task.delay") as mock_delay:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                resp = self.client.post(
                    "/api/repositories/analyse/",
                    {"url": "https://github.com/org/async-repo"},
                    format="json",
                )
                # Must NOT dispatch before transaction commits
                mock_delay.assert_not_called()

            self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED, resp.data)
            repo_id = resp.data["repo_id"]
            self.assertEqual(resp.data["status"], "indexing")
            self.assertEqual(len(callbacks), 1)

            # Simulate transaction commit firing registered callbacks
            for cb in callbacks:
                cb()

            mock_delay.assert_called_once_with(repo_id)
            repo = Repository.objects.get(pk=repo_id)
            self.assertEqual(repo.status, "indexing")
            self.assertEqual(repo.index_status, "indexing")
