"""
Deterministic Unit & Integration Tests for Phase 6 Step 1:
Multi-Agent PR Review & Security Audit Workflow (LangGraph + LangChain + DRF).
"""

import json
import shutil
from unittest.mock import MagicMock, patch

import git
from django.contrib.auth.models import User
from django.conf import settings
from django.test import TestCase, override_settings
from langgraph.checkpoint.memory import InMemorySaver
from rest_framework import status
from rest_framework.test import APIClient

from impact.resolver import SecurityException
from repositories.models import Repository
from agent.models import PRReviewThread
from agent.pr_review_graph import (
    SecurityAuditOutput,
    SecurityFinding,
    VerificationResult,
    build_pr_review_graph,
    build_pr_review_tools,
    get_pr_review_checkpointer,
    resume_pr_review,
    run_pr_review,
)


class _StructuredRunnableStub:
    """Mimics LangChain's Runnable returned by `.with_structured_output(schema)`."""

    def __init__(self, handler, schema_cls):
        self._handler = handler
        self._schema_cls = schema_cls

    def invoke(self, messages, **kwargs):
        return self._handler(messages, self._schema_cls)


class _ChatModelStub:
    """Mimics `ChatGoogleGenerativeAI` exposing `.with_structured_output(...)`."""

    def __init__(self, handler):
        self._handler = handler
        self.calls = 0
        self.schemas = []

    def with_structured_output(self, schema_cls, **kwargs):
        self.schemas.append(schema_cls)

        def _wrapped(messages, s_cls):
            self.calls += 1
            return self._handler(self.calls, messages, s_cls)

        return _StructuredRunnableStub(_wrapped, schema_cls)


class PRReviewGraphTests(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(username='pr_owner', password='pw')
        self.user2 = User.objects.create_user(username='pr_other', password='pw')

        self.repo = Repository.objects.create(
            name='pr-audit-repo',
            owner='testorg',
            url='https://github.com/testorg/pr-audit-repo',
            user=self.user1,
        )

        self.repo_dir = settings.CLONED_REPOS_DIR / f"{self.repo.owner}_{self.repo.name}_{self.repo.id}"
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        # Initialize git repository
        self.git_repo = git.Repo.init(self.repo_dir)
        with self.git_repo.config_writer() as cw:
            cw.set_value("user", "name", "RepoMind Tester")
            cw.set_value("user", "email", "tester@testorg.com")

        # Create multi-file Python project with downstream dependencies & convergence hub
        (self.repo_dir / 'core').mkdir(parents=True, exist_ok=True)
        (self.repo_dir / 'services').mkdir(parents=True, exist_ok=True)
        (self.repo_dir / 'api').mkdir(parents=True, exist_ok=True)

        (self.repo_dir / 'core' / 'auth.py').write_text(
            "def verify_token(token: str) -> bool:\n"
            "    if token == 'hardcoded-secret':\n"
            "        return True\n"
            "    return bool(token and len(token) > 10)\n",
            encoding='utf-8',
        )
        (self.repo_dir / 'core' / 'db.py').write_text(
            "def run_query(user_id: str) -> str:\n"
            "    query = f'SELECT * FROM users WHERE id = {user_id}'\n"
            "    return query\n",
            encoding='utf-8',
        )
        (self.repo_dir / 'services' / 'session.py').write_text(
            "from core.auth import verify_token\n"
            "from core.db import run_query\n\n"
            "def load_user_session(token: str, user_id: str):\n"
            "    if verify_token(token):\n"
            "        return run_query(user_id)\n"
            "    return None\n",
            encoding='utf-8',
        )
        (self.repo_dir / 'api' / 'routes.py').write_text(
            "from services.session import load_user_session\n\n"
            "def get_profile(token: str, user_id: str):\n"
            "    return load_user_session(token, user_id)\n",
            encoding='utf-8',
        )
        (self.repo_dir / '.env').write_text(
            "SECRET_KEY=super-secret-value\n",
            encoding='utf-8',
        )

        self.git_repo.index.add([
            'core/auth.py',
            'core/db.py',
            'services/session.py',
            'api/routes.py',
        ])
        self.git_repo.index.commit("Initial commit for PR review test suite")

    def tearDown(self):
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)

    def _build_default_finding(self) -> SecurityFinding:
        return SecurityFinding(
            severity="high",
            category="security",
            file_path="core/auth.py",
            symbol_name="verify_token",
            start_line=1,
            end_line=4,
            title="Hardcoded bypass token in verify_token",
            description="verify_token accepts a static hardcoded secret string.",
            recommendation="Remove the hardcoded token check and validate against signed credentials.",
        )

    def test_pr_review_graph_executes_3_agents_and_auto_completes(self):
        finding = self._build_default_finding()

        security_llm = _ChatModelStub(
            lambda call_idx, messages, schema: SecurityAuditOutput(
                overall_risk="high",
                summary="Found hardcoded token check in authentication helper.",
                findings=[finding],
            )
        )
        verifier_llm = _ChatModelStub(
            lambda call_idx, messages, schema: VerificationResult(
                is_verified=True,
                verified_findings=[finding],
                missing_evidence=[],
                verifier_notes="All findings verified against core/auth.py lines 1-4.",
            )
        )

        # Also verify bound LangChain tools do not expose tenant arguments
        lc_tools = build_pr_review_tools(self.user1, self.repo.id)
        for lc_tool in lc_tools:
            schema_props = lc_tool.args_schema.model_fields.keys()
            self.assertNotIn("user", schema_props)
            self.assertNotIn("repository_id", schema_props)

        result = run_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            changed_files=["core/auth.py", "core/db.py"],
            pr_title="Update auth and query helpers",
            pr_description="Refactors token verification and query builder.",
            require_approval=False,
            max_revisions=2,
            security_llm=security_llm,
            verifier_llm=verifier_llm,
        )

        # Must be 100% JSON-serializable
        json.dumps(result)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["approval_status"], "auto_approved")
        self.assertEqual(result["overall_risk"], "high")
        self.assertTrue(result["is_verified"])
        self.assertEqual(security_llm.schemas, [SecurityAuditOutput])
        self.assertEqual(verifier_llm.schemas, [VerificationResult])

        # Verify all 5 graph nodes executed in order
        trace_nodes = [step["node"] for step in result["agent_trace"]]
        self.assertEqual(
            trace_nodes,
            [
                "diff_impact_node",
                "security_reviewer_node",
                "citation_verifier_node",
                "human_approval_node",
                "finalize_report_node",
            ],
        )

        # Verify impact report & convergence hub detection
        hubs = [h["file_path"] for h in result["impact_report"]["convergence_hubs"]]
        self.assertIn("services/session.py", hubs)

        # Verify findings & citations accumulated via reducers
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["findings"][0]["symbol_name"], "verify_token")
        cited_files = {c["file_path"] for c in result["evidence_citations"]}
        self.assertIn("core/auth.py", cited_files)
        self.assertIn("core/db.py", cited_files)
        self.assertIn("Hardcoded bypass token in verify_token", result["final_report"])

    def test_pr_review_verifier_triggers_self_correction_loop(self):
        initial_finding = self._build_default_finding()
        refined_finding = SecurityFinding(
            severity="critical",
            category="security",
            file_path="core/db.py",
            symbol_name="run_query",
            start_line=1,
            end_line=3,
            title="SQL injection via unescaped f-string interpolation",
            description="run_query interpolates user_id directly into SQL text.",
            recommendation="Use parameterized SQL queries instead of string formatting.",
        )

        def _security_handler(call_idx, messages, schema):
            if call_idx == 1:
                return SecurityAuditOutput(
                    overall_risk="medium",
                    summary="Initial pass flagged verify_token.",
                    findings=[initial_finding],
                )
            return SecurityAuditOutput(
                overall_risk="critical",
                summary="Second pass inspected services/session.py and confirmed SQLi in run_query.",
                findings=[initial_finding, refined_finding],
            )

        def _verifier_handler(call_idx, messages, schema):
            if call_idx == 1:
                return VerificationResult(
                    is_verified=False,
                    verified_findings=[initial_finding],
                    missing_evidence=["Inspect core/db.py and services/session.py caller flow"],
                    verifier_notes="Need direct inspection of run_query and session caller.",
                )
            return VerificationResult(
                is_verified=True,
                verified_findings=[initial_finding, refined_finding],
                missing_evidence=[],
                verifier_notes="Both findings verified across core/auth.py and core/db.py.",
            )

        result = run_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            changed_files=["core/auth.py", "core/db.py"],
            pr_title="Auth & DB update",
            require_approval=False,
            max_revisions=2,
            security_llm=_ChatModelStub(_security_handler),
            verifier_llm=_ChatModelStub(_verifier_handler),
        )

        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["is_verified"])
        self.assertEqual(result["revision_count"], 2)
        self.assertEqual(len(result["findings"]), 2)
        self.assertEqual(result["overall_risk"], "critical")

        trace_nodes = [step["node"] for step in result["agent_trace"]]
        self.assertEqual(
            trace_nodes,
            [
                "diff_impact_node",
                "security_reviewer_node",
                "citation_verifier_node",
                "security_reviewer_node",
                "citation_verifier_node",
                "human_approval_node",
                "finalize_report_node",
            ],
        )

    def test_pr_review_hitl_interrupt_and_resume_approve_and_reject(self):
        finding = self._build_default_finding()
        security_llm = _ChatModelStub(
            lambda idx, msgs, schema: SecurityAuditOutput(
                overall_risk="high",
                summary="High risk finding detected.",
                findings=[finding],
            )
        )
        verifier_llm = _ChatModelStub(
            lambda idx, msgs, schema: VerificationResult(
                is_verified=True,
                verified_findings=[finding],
                missing_evidence=[],
                verifier_notes="Verified.",
            )
        )

        # 1. Start with require_approval=True -> pauses at HITL gate, then approve
        paused_approve = run_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            changed_files=["core/auth.py"],
            pr_title="HITL approve test",
            require_approval=True,
            security_llm=security_llm,
            verifier_llm=verifier_llm,
        )
        self.assertEqual(paused_approve["status"], "awaiting_approval")
        self.assertEqual(paused_approve["approval_status"], "pending")
        self.assertTrue(paused_approve["thread_id"])
        self.assertEqual(paused_approve["final_report"], "")

        resumed_approve = resume_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            thread_id=paused_approve["thread_id"],
            decision="approve",
            feedback="LGTM after rotating secret.",
        )
        self.assertEqual(resumed_approve["status"], "completed")
        self.assertEqual(resumed_approve["approval_status"], "approved")
        self.assertEqual(resumed_approve["reviewer_feedback"], "LGTM after rotating secret.")
        self.assertIn("LGTM after rotating secret.", resumed_approve["final_report"])
        self.assertEqual(resumed_approve["agent_trace"][-1]["node"], "finalize_report_node")

        # 2. Second run -> pauses at HITL gate, then reject
        paused_reject = run_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            changed_files=["core/auth.py"],
            pr_title="HITL reject test",
            require_approval=True,
            security_llm=security_llm,
            verifier_llm=verifier_llm,
        )
        self.assertEqual(paused_reject["status"], "awaiting_approval")

        resumed_reject = resume_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            thread_id=paused_reject["thread_id"],
            decision="reject",
            feedback="Blocked: remove hardcoded token before merge.",
        )
        self.assertEqual(resumed_reject["status"], "rejected")
        self.assertEqual(resumed_reject["approval_status"], "rejected")
        self.assertIn("Blocked: remove hardcoded token before merge.", resumed_reject["final_report"])

    def test_pr_review_enforces_tenant_isolation_and_path_security(self):
        finding = self._build_default_finding()
        security_llm = _ChatModelStub(
            lambda idx, msgs, schema: SecurityAuditOutput(
                overall_risk="low",
                summary="Clean.",
                findings=[finding],
            )
        )
        verifier_llm = _ChatModelStub(
            lambda idx, msgs, schema: VerificationResult(
                is_verified=True,
                verified_findings=[finding],
                missing_evidence=[],
                verifier_notes="Verified.",
            )
        )

        # User B cannot start a PR review on User A's repo
        with self.assertRaises(Repository.DoesNotExist):
            run_pr_review(
                user=self.user2,
                repository_id=self.repo.id,
                changed_files=["core/auth.py"],
                security_llm=security_llm,
                verifier_llm=verifier_llm,
            )

        # Path traversal (../) is blocked with SecurityException
        with self.assertRaises(SecurityException):
            run_pr_review(
                user=self.user1,
                repository_id=self.repo.id,
                changed_files=["../etc/passwd"],
                security_llm=security_llm,
                verifier_llm=verifier_llm,
            )

        # Sensitive files (.env) are blocked with PermissionError
        with self.assertRaises(PermissionError):
            run_pr_review(
                user=self.user1,
                repository_id=self.repo.id,
                changed_files=[".env"],
                security_llm=security_llm,
                verifier_llm=verifier_llm,
            )

        # User B cannot resume User A's paused thread
        paused = run_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            changed_files=["core/auth.py"],
            require_approval=True,
            security_llm=security_llm,
            verifier_llm=verifier_llm,
        )
        with self.assertRaises(Repository.DoesNotExist):
            resume_pr_review(
                user=self.user2,
                repository_id=self.repo.id,
                thread_id=paused["thread_id"],
                decision="approve",
            )

        # Even if User B owns another repo, User B cannot resume User A's thread_id
        user2_repo = Repository.objects.create(
            name='other-repo',
            owner='otherorg',
            url='https://github.com/otherorg/other-repo',
            user=self.user2,
        )
        user2_dir = settings.CLONED_REPOS_DIR / f"{user2_repo.owner}_{user2_repo.name}_{user2_repo.id}"
        user2_dir.mkdir(parents=True, exist_ok=True)
        try:
            with self.assertRaises(PermissionError):
                resume_pr_review(
                    user=self.user2,
                    repository_id=user2_repo.id,
                    thread_id=paused["thread_id"],
                    decision="approve",
                )
        finally:
            shutil.rmtree(user2_dir, ignore_errors=True)

    def test_pr_review_api_endpoints_start_and_resume(self):
        finding = self._build_default_finding()
        security_llm = _ChatModelStub(
            lambda idx, msgs, schema: SecurityAuditOutput(
                overall_risk="high",
                summary="Hardcoded secret in verify_token.",
                findings=[finding],
            )
        )
        verifier_llm = _ChatModelStub(
            lambda idx, msgs, schema: VerificationResult(
                is_verified=True,
                verified_findings=[finding],
                missing_evidence=[],
                verifier_notes="Verified.",
            )
        )

        client = APIClient()
        start_url = f"/api/repositories/{self.repo.id}/pr-review/"
        resume_url = f"/api/repositories/{self.repo.id}/pr-review/resume/"

        # Unauthenticated request rejected
        unauth_resp = client.post(start_url, {"changed_files": ["core/auth.py"]}, format="json")
        self.assertEqual(unauth_resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # User B gets 404 on User A's repository
        client.force_authenticate(user=self.user2)
        other_resp = client.post(start_url, {"changed_files": ["core/auth.py"]}, format="json")
        self.assertEqual(other_resp.status_code, status.HTTP_404_NOT_FOUND)

        # Authenticate as owner
        client.force_authenticate(user=self.user1)

        # Validation error for empty changed_files
        bad_resp = client.post(start_url, {"changed_files": []}, format="json")
        self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Security blocks for ../ and .env return 403
        traversal_resp = client.post(start_url, {"changed_files": ["../secret.py"]}, format="json")
        self.assertEqual(traversal_resp.status_code, status.HTTP_403_FORBIDDEN)

        env_resp = client.post(start_url, {"changed_files": [".env"]}, format="json")
        self.assertEqual(env_resp.status_code, status.HTTP_403_FORBIDDEN)

        # Patch ChatGoogleGenerativeAI so full view -> graph -> LLM structured output path runs
        def _fake_chat_model(*args, **kwargs):
            return _ChatModelStub(
                lambda idx, msgs, schema: (
                    SecurityAuditOutput(
                        overall_risk="high",
                        summary="Hardcoded secret in verify_token.",
                        findings=[finding],
                    )
                    if schema is SecurityAuditOutput
                    else VerificationResult(
                        is_verified=True,
                        verified_findings=[finding],
                        missing_evidence=[],
                        verifier_notes="Verified via API.",
                    )
                )
            )

        with patch("agent.pr_review_graph.ChatGoogleGenerativeAI", side_effect=_fake_chat_model), \
             patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}):
            start_resp = client.post(
                start_url,
                {
                    "changed_files": ["core/auth.py", "core/db.py"],
                    "pr_title": "Security PR",
                    "pr_description": "Test API flow",
                    "require_approval": True,
                    "max_revisions": 2,
                },
                format="json",
            )

            self.assertEqual(start_resp.status_code, status.HTTP_200_OK, start_resp.data)
            self.assertEqual(start_resp.data["status"], "awaiting_approval")
            self.assertEqual(start_resp.data["approval_status"], "pending")
            self.assertEqual(len(start_resp.data["findings"]), 1)
            thread_id = start_resp.data["thread_id"]
            self.assertTrue(thread_id)

            # Invalid resume decision returns 400
            bad_resume = client.post(
                resume_url,
                {"thread_id": thread_id, "decision": "maybe"},
                format="json",
            )
            self.assertEqual(bad_resume.status_code, status.HTTP_400_BAD_REQUEST)

            # Resume with approve
            resume_resp = client.post(
                resume_url,
                {
                    "thread_id": thread_id,
                    "decision": "approve",
                    "feedback": "Approved via REST API.",
                },
                format="json",
            )
            self.assertEqual(resume_resp.status_code, status.HTTP_200_OK, resume_resp.data)
            self.assertEqual(resume_resp.data["status"], "completed")
            self.assertEqual(resume_resp.data["approval_status"], "approved")
            self.assertEqual(resume_resp.data["reviewer_feedback"], "Approved via REST API.")
            self.assertIn("Approved via REST API.", resume_resp.data["final_report"])

    def test_get_pr_review_checkpointer_selects_backend_and_enforces_db_thread_ownership(self):
        # 1. On SQLite without DATABASE_URL -> returns InMemorySaver
        with override_settings(DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}), \
             patch.dict("os.environ", {"DATABASE_URL": ""}, clear=False):
            saver = get_pr_review_checkpointer()
            self.assertIsInstance(saver, InMemorySaver)

        # 2. When PostgreSQL is configured -> initializes PostgresSaver via ConnectionPool and calls setup()
        fake_pool = MagicMock()
        fake_pg_saver = MagicMock()
        with override_settings(
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.postgresql",
                    "NAME": "repomind",
                    "USER": "repomind",
                    "PASSWORD": "pw",
                    "HOST": "db",
                    "PORT": "5432",
                }
            }
        ), \
             patch("psycopg_pool.ConnectionPool", return_value=fake_pool) as mock_pool_cls, \
             patch("langgraph.checkpoint.postgres.PostgresSaver", return_value=fake_pg_saver) as mock_saver_cls:
            pg_checkpointer = get_pr_review_checkpointer()

        self.assertIs(pg_checkpointer, fake_pg_saver)
        mock_pool_cls.assert_called_once()
        pool_kwargs = mock_pool_cls.call_args.kwargs
        self.assertEqual(pool_kwargs["kwargs"], {"autocommit": True, "prepare_threshold": 0})
        mock_saver_cls.assert_called_once_with(fake_pool)
        fake_pg_saver.setup.assert_called_once()

        # 3. Cross-worker / restart ownership isolation: even after wiping in-memory graph state,
        #    User B cannot resume User A's thread_id because ownership is persisted in PRReviewThread.
        finding = self._build_default_finding()
        security_llm = _ChatModelStub(
            lambda idx, msgs, schema: SecurityAuditOutput(
                overall_risk="high",
                summary="High risk finding.",
                findings=[finding],
            )
        )
        verifier_llm = _ChatModelStub(
            lambda idx, msgs, schema: VerificationResult(
                is_verified=True,
                verified_findings=[finding],
                missing_evidence=[],
                verifier_notes="Verified.",
            )
        )

        paused = run_pr_review(
            user=self.user1,
            repository_id=self.repo.id,
            changed_files=["core/auth.py"],
            require_approval=True,
            security_llm=security_llm,
            verifier_llm=verifier_llm,
        )
        thread_id = paused["thread_id"]
        self.assertTrue(PRReviewThread.objects.filter(thread_id=thread_id, user=self.user1, repository=self.repo).exists())

        user2_repo = Repository.objects.create(
            name="worker2-repo",
            owner="otherorg",
            url="https://github.com/otherorg/worker2-repo",
            user=self.user2,
        )
        user2_dir = settings.CLONED_REPOS_DIR / f"{user2_repo.owner}_{user2_repo.name}_{user2_repo.id}"
        user2_dir.mkdir(parents=True, exist_ok=True)
        try:
            fresh_graph = build_pr_review_graph(InMemorySaver())
            with patch("agent.pr_review_graph.PR_REVIEW_GRAPH", fresh_graph), \
                 patch("agent.pr_review_graph._get_active_pr_review_graph", return_value=fresh_graph):
                with self.assertRaises(PermissionError):
                    resume_pr_review(
                        user=self.user2,
                        repository_id=user2_repo.id,
                        thread_id=thread_id,
                        decision="approve",
                    )
        finally:
            shutil.rmtree(user2_dir, ignore_errors=True)
