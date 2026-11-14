"""
API Views for the RepoMind Nexus Agent Investigation Engine (Phase 5 Step 5.3).

Provides:
- RepositoryInvestigateView: Dedicated endpoint for initiating evidence-driven
  ReAct investigations with automatic ChatSession and ChatMessage persistence.
"""

import logging
from typing import Optional, Dict, Any, List

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated

from repositories.models import Repository, ChatSession, ChatMessage
from impact.resolver import SecurityException
from .engine import run_agent_investigation

logger = logging.getLogger(__name__)


def _auto_title_from_question(question: str) -> str:
    """Generate a short session title from the first user question."""
    words = question.strip().split()
    title = ' '.join(words[:6])
    if len(words) > 6:
        title += '...'
    return title or 'New Chat'


class RepositoryInvestigateView(APIView):
    """
    POST /api/repositories/<id>/investigate/

    Initiate an autonomous, evidence-driven ReAct investigation on a repository.
    Executes multi-turn Gemini function calling with deterministic repository tools,
    auto-harvests citations, and persists the investigation into chat sessions.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, pk: int):
        # 1. Verify repository ownership
        try:
            repo = Repository.objects.get(pk=pk, user=request.user)
        except Repository.DoesNotExist:
            return Response(
                {'error': 'Repository not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # 2. Extract and validate query / message
        raw_query = request.data.get('query') or request.data.get('message')
        if not raw_query or not isinstance(raw_query, str) or not raw_query.strip():
            return Response(
                {'error': 'A non-empty "query" or "message" string is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        query = raw_query.strip()
        if len(query) > 4000:
            return Response(
                {'error': 'Query exceeds maximum allowed length of 4000 characters.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 3. Resolve or create ChatSession
        session_id = request.data.get('session_id')
        if session_id:
            try:
                session = ChatSession.objects.get(pk=session_id, repository=repo, user=request.user)
            except ChatSession.DoesNotExist:
                return Response(
                    {'error': 'ChatSession not found.'},
                    status=status.HTTP_404_NOT_FOUND,
                )
        else:
            session = ChatSession.objects.create(
                user=request.user,
                repository=repo,
                title=_auto_title_from_question(query),
            )

        # 4. Extract prior conversation history & prior citations
        chat_history: List[Dict[str, str]] = []
        prior_citations: List[Dict[str, Any]] = []
        for msg in session.messages.order_by('created_at'):
            role = 'user' if msg.role == ChatMessage.ROLE_USER else 'model'
            chat_history.append({'role': role, 'content': msg.content})
            if msg.role == ChatMessage.ROLE_ASSISTANT and msg.sources:
                if isinstance(msg.sources, list):
                    for src in msg.sources:
                        if isinstance(src, dict) and src not in prior_citations:
                            prior_citations.append(src)

        # 5. Persist user message
        ChatMessage.objects.create(
            session=session,
            role=ChatMessage.ROLE_USER,
            content=query,
        )

        # 6. Parse options
        max_iterations = request.data.get('max_iterations', 8)
        try:
            max_iterations = int(max_iterations)
        except (TypeError, ValueError):
            max_iterations = 8
        safe_max_iterations = max(1, min(max_iterations, 12))

        route_mode = request.data.get('route_mode', 'auto')
        if not isinstance(route_mode, str) or route_mode.lower() not in ('auto', 'investigate', 'conversational'):
            route_mode = 'auto'
        else:
            route_mode = route_mode.lower()

        use_cache = request.data.get('use_cache', True)
        if isinstance(use_cache, str):
            use_cache = use_cache.lower() not in ('false', '0', 'no')
        else:
            use_cache = bool(use_cache)

        include_trace = request.data.get('include_trace', True)
        if isinstance(include_trace, str):
            include_trace = include_trace.lower() not in ('false', '0', 'no')

        llm_client = getattr(request, '_llm_client', None)

        # 7. Execute agent investigation
        try:
            result = run_agent_investigation(
                user=request.user,
                repository_id=repo.id,
                query=query,
                max_iterations=safe_max_iterations,
                chat_history=chat_history,
                llm_client=llm_client,
                route_mode=route_mode,
                prior_citations=prior_citations,
                use_cache=use_cache,
            )
        except SecurityException as e:
            logger.warning("Security exception during agent investigation: %s", e)
            return Response(
                {'error': f"Security violation: {str(e)}"},
                status=status.HTTP_403_FORBIDDEN,
            )
        except FileNotFoundError as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except RuntimeError as e:
            logger.error("Agent runtime error for repo %d: %s", repo.id, e)
            err_msg = str(e)
            err_lower = err_msg.lower()
            if any(term in err_lower for term in ['503', 'unavailable', 'high demand', 'capacity', 'overloaded']):
                safe_message = 'The AI model is currently experiencing high demand. Please wait a few moments and try again.'
            elif any(term in err_lower for term in ['429', 'rate limit', 'quota', 'resource_exhausted']):
                safe_message = 'AI rate limit reached. Please wait a moment before sending another investigation request.'
            else:
                safe_message = err_msg
            return Response(
                {'error': safe_message},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as e:
            logger.exception("Unexpected error in RepositoryInvestigateView for repo %d: %s", repo.id, e)
            err_msg = str(e)
            err_lower = err_msg.lower()
            if any(term in err_lower for term in ['nodename', 'servname', 'connecterror', 'name resolution', 'connection refused']):
                safe_message = 'Network connection failed. Unable to reach the AI model service. Please verify your internet connection.'
                status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            elif any(term in err_lower for term in ['503', 'unavailable', 'high demand', 'capacity', 'overloaded']):
                safe_message = 'The AI model is currently experiencing high demand. Please wait a few moments and try again.'
                status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            elif any(term in err_lower for term in ['429', 'rate limit', 'quota', 'resource_exhausted']):
                safe_message = 'AI rate limit or free-tier quota reached. Please wait a few moments before trying again.'
                status_code = status.HTTP_429_TOO_MANY_REQUESTS
            else:
                safe_message = f'Investigation error: {err_msg}' if err_msg else 'An unexpected error occurred during investigation. Please try again.'
                status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
            return Response(
                {'error': safe_message},
                status=status_code,
            )

        # 8. Persist assistant message
        assistant_msg = ChatMessage.objects.create(
            session=session,
            role=ChatMessage.ROLE_ASSISTANT,
            content=result.get('answer', ''),
            sources=result.get('evidence_citations', []),
        )

        if session.title == 'New Chat':
            session.title = _auto_title_from_question(query)
        session.save(update_fields=['title', 'updated_at'])

        # 9. Format response payload
        response_data: Dict[str, Any] = {
            'answer': result.get('answer', ''),
            'response': result.get('answer', ''),
            'session_id': session.id,
            'message_id': assistant_msg.id,
            'title': session.title,
            'status': result.get('status', 'completed'),
            'mode': result.get('mode', 'investigate'),
            'cache_hit': result.get('cache_hit', False),
            'repo_revision': result.get('repo_revision', ''),
            'repository_id': repo.id,
            'evidence_citations': result.get('evidence_citations', []),
            'sources': result.get('evidence_citations', []),
            'visited_files': result.get('visited_files', []),
            'tools_used': result.get('tools_used', []),
            'summary': result.get('summary', {}),
        }

        if include_trace:
            response_data['investigation_trace'] = result.get('investigation_trace', [])

        return Response(response_data, status=status.HTTP_200_OK)

