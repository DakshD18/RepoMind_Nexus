"""
Agent Semantic Cache Database Models (Phase 5.5).
"""

from django.db import models


class AgentSemanticCache(models.Model):
    """
    Revision-aware semantic cache entry for agent investigation results.
    Tied to both repository and the exact content/git revision hash of the repo on disk.
    Any file edit or commit produces a new revision hash, automatically invalidating stale entries.
    """
    repository = models.ForeignKey(
        'repositories.Repository',
        on_delete=models.CASCADE,
        related_name='agent_semantic_caches',
    )
    repo_revision = models.CharField(max_length=128, db_index=True)
    query_text = models.TextField()
    normalized_query_hash = models.CharField(max_length=64, db_index=True)
    query_embedding = models.JSONField(default=list, blank=True)
    response_payload = models.JSONField()
    hit_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    last_hit_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['repository', 'repo_revision']),
            models.Index(fields=['repository', 'repo_revision', 'normalized_query_hash']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['repository', 'repo_revision', 'normalized_query_hash'],
                name='unique_repo_revision_query_hash',
            ),
        ]
        ordering = ['-last_hit_at']

    def __str__(self) -> str:
        return f"AgentSemanticCache(repo={self.repository_id}, rev={self.repo_revision[:8]}, query='{self.query_text[:30]}')"

