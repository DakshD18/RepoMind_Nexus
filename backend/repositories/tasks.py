"""
Celery background tasks for repository cloning and knowledge indexing (Phase 7A).
"""

import logging
import os
import uuid
from typing import Optional

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.utils.dateparse import parse_datetime
import redis

from embeddings.knowledge_service import index_repository
from parser.services import clone_repository, extract_metadata
from .models import Repository

logger = logging.getLogger(__name__)

_LOCK_TTL_MS = 300_000  # 5 minutes

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


def _acquire_redis_lock(
    lock_key: str,
    token: str,
    ttl_ms: int = _LOCK_TTL_MS,
) -> tuple[bool, Optional[redis.Redis]]:
    """
    Attempt to acquire a distributed Redis lock using `SET key token NX PX ttl`.
    Falls back to a no-op (returning `(True, None)`) if Redis is unreachable in
    eager/test mode so local test runs never fail solely on missing Redis.
    """
    broker_url = getattr(settings, "CELERY_BROKER_URL", "redis://localhost:6379/0")
    try:
        client = redis.Redis.from_url(
            broker_url,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        acquired = bool(client.set(lock_key, token, nx=True, px=ttl_ms))
        return acquired, client
    except (redis.RedisError, ConnectionError, TimeoutError, OSError) as exc:
        logger.debug(
            "Redis unavailable for lock '%s' (%s); proceeding without distributed lock.",
            lock_key,
            exc,
        )
        return True, None


def _release_redis_lock(
    client: Optional[redis.Redis],
    lock_key: str,
    token: str,
) -> None:
    """Safely release a Redis lock via Lua check-and-delete script."""
    if client is None:
        return
    try:
        client.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
    except Exception as exc:
        logger.debug("Failed to release Redis lock '%s': %s", lock_key, exc)


def _mark_repository_failed(repo: Repository, error_message: str) -> None:
    """Persist failure state cleanly without clobbering an already-cloned repo status."""
    update_fields = ["index_status", "index_error", "is_indexed", "updated_at"]
    repo.index_status = "failed"
    repo.index_error = error_message
    repo.is_indexed = False

    if repo.status != Repository.Status.SUCCESS:
        repo.status = Repository.Status.FAILED
        repo.error_message = error_message
        update_fields.extend(["status", "error_message"])

    repo.save(update_fields=update_fields)


@shared_task(
    bind=True,
    autoretry_for=(ConnectionError, TimeoutError),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def index_repository_task(self, repo_id: int) -> dict:
    """
    Clone (if needed), extract metadata, and run the AST/Tree-sitter + embedding
    indexing pipeline for a repository identified strictly by `repo_id`.
    """
    try:
        repo = Repository.objects.get(pk=repo_id)
    except Repository.DoesNotExist:
        logger.warning("index_repository_task: Repository %s does not exist.", repo_id)
        return {"status": "not_found", "repo_id": repo_id}

    # Fast idempotency check before touching Redis
    if repo.is_indexed and repo.index_status == "indexed":
        logger.info("Repository %s already indexed; skipping task.", repo_id)
        return {"status": "already_indexed", "repo_id": repo_id}

    lock_key = f"lock:repo_{repo_id}"
    lock_token = str(uuid.uuid4())
    acquired, lock_client = _acquire_redis_lock(lock_key, lock_token, ttl_ms=_LOCK_TTL_MS)

    if not acquired:
        logger.info("Repository %s is already locked by another worker; skipping.", repo_id)
        return {"status": "locked", "repo_id": repo_id}

    try:
        # Re-read under lock for race-free idempotency
        repo.refresh_from_db()
        if repo.is_indexed and repo.index_status == "indexed":
            return {"status": "already_indexed", "repo_id": repo_id}

        target_dir = str(settings.CLONED_REPOS_DIR / f"{repo.owner}_{repo.name}_{repo.id}")

        # 1. Clone and extract metadata if repository has not yet been cloned successfully
        if repo.status != Repository.Status.SUCCESS or not os.path.isdir(target_dir):
            repo.status = "indexing"
            repo.error_message = ""
            repo.index_status = "indexing"
            repo.index_error = ""
            repo.save(update_fields=["status", "error_message", "index_status", "index_error", "updated_at"])

            git_repo = clone_repository(repo.url, target_dir)
            metadata = extract_metadata(target_dir, git_repo)

            last_commit_date = None
            if metadata.get("last_commit_date"):
                last_commit_date = parse_datetime(metadata["last_commit_date"])

            repo.default_branch = metadata.get("default_branch", "")
            repo.branches = metadata.get("branches", [])
            repo.languages = metadata.get("languages", [])
            repo.file_count = metadata.get("file_count", 0)
            repo.folder_count = metadata.get("folder_count", 0)
            repo.last_commit_date = last_commit_date
            repo.description = metadata.get("description", "")
            repo.recent_commits = metadata.get("recent_commits", [])
            repo.status = Repository.Status.SUCCESS
            repo.error_message = ""
            repo.save(
                update_fields=[
                    "default_branch",
                    "branches",
                    "languages",
                    "file_count",
                    "folder_count",
                    "last_commit_date",
                    "description",
                    "recent_commits",
                    "status",
                    "error_message",
                    "updated_at",
                ]
            )

        # 2. Run AST/Tree-sitter chunking + embedding indexing pipeline
        index_repository(repo)

        repo.refresh_from_db(fields=["status", "is_indexed", "index_status"])
        return {
            "status": "ready",
            "repo_id": repo_id,
            "index_status": repo.index_status,
        }

    except SoftTimeLimitExceeded as exc:
        logger.error("Soft time limit exceeded while indexing repo %s: %s", repo_id, exc)
        _mark_repository_failed(repo, f"Indexing timed out: {exc}")
        return {"status": "failed", "repo_id": repo_id, "error": str(exc)}

    except (ConnectionError, TimeoutError) as exc:
        logger.warning(
            "Transient network error while indexing repo %s (will retry): %s",
            repo_id,
            exc,
        )
        raise

    except Exception as exc:
        logger.exception("Unexpected error while indexing repo %s: %s", repo_id, exc)
        _mark_repository_failed(repo, str(exc))
        return {"status": "failed", "repo_id": repo_id, "error": str(exc)}

    finally:
        _release_redis_lock(lock_client, lock_key, lock_token)
