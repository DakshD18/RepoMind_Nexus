"""
Revision-Aware Semantic Cache for RepoMind Agent (Phase 5.5 Step 3).

Guarantees:
1. Exact match tier (O(1) lookup by normalized query hash).
2. Semantic vector similarity tier (cosine similarity >= threshold).
3. Revision binding: cache entries are strictly scoped to (repository_id, repo_revision).
   Any file modification or git commit on disk changes repo_revision, automatically
   invalidating stale entries with zero manual cache purges.
4. Tenant safety: callers must authenticate repository ownership upfront before lookup.
"""

import copy
import hashlib
import logging
import math
import re
from typing import Dict, List, Any, Optional, Callable

from .models import AgentSemanticCache

logger = logging.getLogger(__name__)


# ─── 1. Query Normalization & Hashing ─────────────────────────────────────────

def normalize_query(query: str) -> str:
    """
    Normalize query text for deterministic hashing and token extraction.
    Lowercases, strips leading/trailing whitespace, replaces punctuation with spaces,
    and collapses multiple whitespace sequences into single spaces.
    """
    if not query or not isinstance(query, str):
        return ""
    text = query.lower().strip()
    text = re.sub(r'[^\w\s]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def compute_query_hash(query: str) -> str:
    """
    Compute a deterministic 64-character SHA-256 hash of the normalized query text.
    """
    norm = normalize_query(query)
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()


# ─── 2. Embedding Computation & Similarity ────────────────────────────────────

def _deterministic_token_vector(text: str, dim: int = 128) -> List[float]:
    """
    Fast deterministic character-trigram and word token hashing vector.
    Used as a robust zero-dependency fallback when sentence-transformers / torch
    is not installed or unavailable in the local environment.
    """
    norm = normalize_query(text)
    if not norm:
        return [0.0] * dim

    vec = [0.0] * dim
    tokens = norm.split()
    for token in tokens:
        idx = int(hashlib.md5(token.encode('utf-8')).hexdigest(), 16) % dim
        vec[idx] += 1.0

    for i in range(len(norm) - 2):
        tri = norm[i:i + 3]
        idx = int(hashlib.md5(tri.encode('utf-8')).hexdigest(), 16) % dim
        vec[idx] += 0.5

    mag = math.sqrt(sum(x * x for x in vec))
    if mag > 0:
        return [round(x / mag, 6) for x in vec]
    return [0.0] * dim


def compute_query_embedding(
    query: str,
    embed_fn: Optional[Callable[[str], List[float]]] = None,
) -> List[float]:
    """
    Compute a normalized query embedding vector.
    Uses custom embed_fn if provided; otherwise attempts RepoMind's embedding service,
    falling back gracefully to deterministic token vectors.
    """
    if embed_fn is not None:
        try:
            vec = embed_fn(query)
            if vec and isinstance(vec, list):
                return vec
        except Exception as e:
            logger.warning("Custom embed_fn failed: %s; falling back to token vector", e)

    # Attempt primary embeddings service if available
    try:
        from embeddings.embedding_service import embed_text
        vec = embed_text(query)
        if vec and any(v != 0.0 for v in vec):
            return vec
    except Exception:
        pass

    return _deterministic_token_vector(query)


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    """Compute cosine similarity between two float vectors, clamped to [0.0, 1.0]."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    mag_a = math.sqrt(sum(a * a for a in vec_a))
    mag_b = math.sqrt(sum(b * b for b in vec_b))
    if mag_a == 0.0 or mag_b == 0.0:
        return 0.0
    val = dot / (mag_a * mag_b)
    return max(0.0, min(1.0, val))


# ─── 3. Cache Lookup & Storage ────────────────────────────────────────────────

def lookup_semantic_cache(
    repository_id: int,
    repo_revision: str,
    query: str,
    similarity_threshold: float = 0.92,
    embed_fn: Optional[Callable[[str], List[float]]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Lookup a cached investigation result for a specific repository at a specific revision.

    Waterfall:
    1. Tier 1: Exact match on normalized_query_hash.
    2. Tier 2: Vector similarity lookup among candidate entries for (repository, repo_revision).
       Selects candidate with highest cosine similarity >= similarity_threshold.

    On a hit: increments hit_count and returns response_payload enriched with
    cache_hit=True, cache_similarity, repo_revision, and mode='semantic_cache'.
    """
    if not repository_id or not repo_revision or not query:
        return None

    candidates = list(
        AgentSemanticCache.objects.filter(
            repository_id=repository_id,
            repo_revision=repo_revision,
        )
    )
    if not candidates:
        return None

    q_hash = compute_query_hash(query)
    hit_entry: Optional[AgentSemanticCache] = None
    hit_score = 1.0

    # Tier 1: Exact hash match
    for cand in candidates:
        if cand.normalized_query_hash == q_hash:
            hit_entry = cand
            hit_score = 1.0
            break

    # Tier 2: Vector cosine similarity
    if hit_entry is None:
        q_vec = compute_query_embedding(query, embed_fn=embed_fn)
        best_cand: Optional[AgentSemanticCache] = None
        best_sim = -1.0
        for cand in candidates:
            if cand.query_embedding:
                sim = cosine_similarity(q_vec, cand.query_embedding)
                if sim > best_sim:
                    best_sim = sim
                    best_cand = cand

        if best_cand and best_sim >= similarity_threshold:
            hit_entry = best_cand
            hit_score = best_sim

    if hit_entry is None:
        return None

    # Cache Hit: increment hit counter
    hit_entry.hit_count = (hit_entry.hit_count or 0) + 1
    hit_entry.save(update_fields=['hit_count', 'last_hit_at'])

    payload = copy.deepcopy(hit_entry.response_payload)
    payload['cache_hit'] = True
    payload['cache_similarity'] = round(hit_score, 4)
    payload['repo_revision'] = repo_revision
    payload['mode'] = 'semantic_cache'

    summary = payload.get('summary', {})
    if isinstance(summary, dict):
        summary['cache_hit'] = True
        summary['cache_similarity'] = round(hit_score, 4)
        summary['repo_revision'] = repo_revision
        summary['mode'] = 'semantic_cache'
        payload['summary'] = summary

    return payload


def store_semantic_cache(
    repository_id: int,
    repo_revision: str,
    query: str,
    response_payload: Dict[str, Any],
    embed_fn: Optional[Callable[[str], List[float]]] = None,
) -> Optional[AgentSemanticCache]:
    """
    Persist a completed investigation result into the semantic cache.
    Only stores successful completed investigations with non-empty answers.
    Upserts by (repository_id, repo_revision, normalized_query_hash).
    """
    if not isinstance(response_payload, dict):
        return None
    if response_payload.get('status') != 'completed':
        return None
    answer = (response_payload.get('answer') or '').strip()
    if not answer:
        return None

    clean_q = (query or '').strip()
    if not clean_q:
        return None

    norm_hash = compute_query_hash(clean_q)
    embedding = compute_query_embedding(clean_q, embed_fn=embed_fn)

    clean_payload = copy.deepcopy(response_payload)
    clean_payload.pop('cache_hit', None)
    clean_payload.pop('cache_similarity', None)

    cache_obj, _ = AgentSemanticCache.objects.update_or_create(
        repository_id=repository_id,
        repo_revision=repo_revision,
        normalized_query_hash=norm_hash,
        defaults={
            'query_text': clean_q,
            'query_embedding': embedding,
            'response_payload': clean_payload,
        },
    )
    return cache_obj

