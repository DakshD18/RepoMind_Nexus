"""
Test Suite for Unified Agent Tool Registry & Read-Only Repository Tools (Phase 5 Step 5.1).

Covers:
1. Declarative 9-tool registry schema validity and google.genai FunctionDeclaration conversion.
2. Server-side tenant isolation across all 9 tools (preventing IDOR).
3. Safe file reading: 1-indexed line slicing, window clamping (max 150 lines), character capping (8k chars), and continuation hints.
4. Security guardrails: Path traversal blocking (SecurityException) and sensitive file rejection (PermissionError).
5. Scoped symbol extraction (AST/Tree-sitter) and Git commit history retrieval.
6. Repository health metric snapshot retrieval and baseline scan fallback.
7. Repository code search (CodeChunk retrieval, vector stripping, score formatting).
8. Unified tool dispatcher (execute_agent_tool) with recoverable error formatting and security fail-loud behavior.
"""

import os
import json
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock
from typing import Optional, List, Tuple, Dict, Any
import git

from django.test import TestCase
from django.contrib.auth.models import User
from django.conf import settings
from rest_framework.test import APIClient
from rest_framework import status

from repositories.models import Repository, ChatSession, ChatMessage
from agent.models import AgentSemanticCache
from agent.cache import (
    lookup_semantic_cache,
    store_semantic_cache,
    compute_query_hash,
    normalize_query,
    cosine_similarity,
)
from impact.graph import get_repository_revision
from embeddings.models import CodeChunk
from health.models import RepositoryHealthSnapshot
from impact.resolver import SecurityException

from agent.tools import (
    search_repository,
    read_file,
    read_symbol,
    get_file_symbols,
    get_repository_health,
    get_git_history,
    list_impact_files,
    analyze_file_impact_tool,
    analyze_multi_file_impact_tool,
    analyze_symbol_impact_tool,
    execute_agent_tool,
    get_gemini_tools,
    UNIFIED_AGENT_TOOL_SCHEMAS,
)
from agent.engine import (
    run_agent_investigation,
    run_conversational_turn,
    classify_query_intent,
    AgentInvestigationState,
    AgentStep,
    _harvest_citations,
)
from agent.prompts import (
    AGENT_SYSTEM_INSTRUCTION,
    FORCED_SYNTHESIS_PROMPT,
    INTENT_ROUTER_PROMPT,
    CONVERSATIONAL_AGENT_SYSTEM_INSTRUCTION,
)


class UnifiedAgentToolsTests(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(username='tenant_owner', password='pw')
        self.user2 = User.objects.create_user(username='attacker_or_other', password='pw')

        self.repo1 = Repository.objects.create(
            name='alpha-repo',
            owner='testcorp',
            url='https://github.com/testcorp/alpha-repo',
            user=self.user1,
        )

        self.repo1_dir = settings.CLONED_REPOS_DIR / f"{self.repo1.owner}_{self.repo1.name}_{self.repo1.id}"
        if self.repo1_dir.exists():
            shutil.rmtree(self.repo1_dir, ignore_errors=True)
        self.repo1_dir.mkdir(parents=True, exist_ok=True)

        # Initialize real git repo in repo1_dir
        self.git_repo = git.Repo.init(self.repo1_dir)
        with self.git_repo.config_writer() as cw:
            cw.set_value("user", "name", "Test Committer")
            cw.set_value("user", "email", "test@testcorp.com")

        # Create basic source tree
        (self.repo1_dir / 'api').mkdir(parents=True, exist_ok=True)
        (self.repo1_dir / 'api' / 'models.py').write_text(
            "class UserModel:\n    def get_id(self):\n        return 1\n",
            encoding='utf-8',
        )
        (self.repo1_dir / 'api' / 'views.py').write_text(
            "from api.models import UserModel\ndef show_user():\n    u = UserModel()\n    return u.get_id()\n",
            encoding='utf-8',
        )

        # Git initial commit
        self.git_repo.index.add(['api/models.py', 'api/views.py'])
        self.first_commit = self.git_repo.index.commit("Initial setup of models and views")

    def tearDown(self):
        if self.repo1_dir.exists():
            shutil.rmtree(self.repo1_dir, ignore_errors=True)

    # ─── Test 1: Registry Schemas & Gemini Declarations ───────────────────────

    def test_unified_registry_has_all_10_tools_and_valid_gemini_declarations(self):
        """
        Registry must contain exactly 10 tools without leaking tenant fields (user, repository_id)
        and successfully convert to google.genai types.Tool.
        """
        self.assertEqual(len(UNIFIED_AGENT_TOOL_SCHEMAS), 10)

        expected_names = {
            'search_repository',
            'read_file',
            'read_symbol',
            'get_file_symbols',
            'get_repository_health',
            'get_git_history',
            'list_impact_files',
            'analyze_file_impact',
            'analyze_multi_file_impact',
            'analyze_symbol_impact',
        }
        registered_names = {s['name'] for s in UNIFIED_AGENT_TOOL_SCHEMAS}
        self.assertEqual(registered_names, expected_names)

        # Ensure no schema accepts tenant arguments
        for s in UNIFIED_AGENT_TOOL_SCHEMAS:
            props = s.get('parameters', {}).get('properties', {})
            self.assertNotIn('user', props, f"Tool '{s['name']}' must not leak 'user' in schema")
            self.assertNotIn('repository_id', props, f"Tool '{s['name']}' must not leak 'repository_id' in schema")

        # Test Gemini types.Tool conversion
        gemini_tools = get_gemini_tools()
        self.assertEqual(len(gemini_tools), 1)
        declarations = gemini_tools[0].function_declarations
        self.assertEqual(len(declarations), 10)

        decl_names = {d.name for d in declarations}
        self.assertEqual(decl_names, expected_names)

    # ─── Test 2: Server-Side Tenant Isolation Across All Tools ────────────────

    def test_tenant_isolation_across_all_tools(self):
        """
        Calling any of the 10 tools on repo1 using user2 must raise Repository.DoesNotExist,
        both directly and via execute_agent_tool (which must fail loud).
        """
        # Direct calls
        with self.assertRaises(Repository.DoesNotExist):
            search_repository(self.user2, self.repo1.id, "user")

        with self.assertRaises(Repository.DoesNotExist):
            read_file(self.user2, self.repo1.id, "api/models.py")

        with self.assertRaises(Repository.DoesNotExist):
            read_symbol(self.user2, self.repo1.id, "api/models.py", "UserModel")

        with self.assertRaises(Repository.DoesNotExist):
            get_file_symbols(self.user2, self.repo1.id, "api/models.py")

        with self.assertRaises(Repository.DoesNotExist):
            get_repository_health(self.user2, self.repo1.id)

        with self.assertRaises(Repository.DoesNotExist):
            get_git_history(self.user2, self.repo1.id)

        with self.assertRaises(Repository.DoesNotExist):
            list_impact_files(self.user2, self.repo1.id)

        with self.assertRaises(Repository.DoesNotExist):
            analyze_file_impact_tool(self.user2, self.repo1.id, "api/models.py")

        with self.assertRaises(Repository.DoesNotExist):
            analyze_multi_file_impact_tool(self.user2, self.repo1.id, ["api/models.py"])

        with self.assertRaises(Repository.DoesNotExist):
            analyze_symbol_impact_tool(self.user2, self.repo1.id, "api/models.py", "UserModel")

        # Dispatcher calls (must raise Repository.DoesNotExist even when raise_errors=False)
        with self.assertRaises(Repository.DoesNotExist):
            execute_agent_tool(
                self.user2,
                self.repo1.id,
                'search_repository',
                {'query': 'user'},
                raise_errors=False,
            )

        with self.assertRaises(Repository.DoesNotExist):
            execute_agent_tool(
                self.user2,
                self.repo1.id,
                'read_file',
                {'file_path': 'api/models.py'},
                raise_errors=False,
            )

        with self.assertRaises(Repository.DoesNotExist):
            execute_agent_tool(
                self.user2,
                self.repo1.id,
                'read_symbol',
                {'file_path': 'api/models.py', 'symbol_name': 'UserModel'},
                raise_errors=False,
            )

    # ─── Test 3: Read File Line Slicing & Truncation ──────────────────────────

    def test_read_file_line_slicing_and_truncation(self):
        """
        Verify line slicing, max window clamping (150 lines), character limits (8000 chars),
        and continuation hints.
        """
        # Create a 200-line file
        test_file = self.repo1_dir / 'large_file.py'
        lines = [f"# Line {i:03d}: print('code {i}')\n" for i in range(1, 201)]
        test_file.write_text("".join(lines), encoding='utf-8')

        # 1. Default window (start_line=1, end_line=120)
        res = read_file(self.user1, self.repo1.id, 'large_file.py', start_line=1, end_line=120)
        self.assertEqual(res['start_line'], 1)
        self.assertEqual(res['end_line'], 120)
        self.assertEqual(res['total_lines'], 200)
        self.assertTrue(res['truncated'])
        self.assertIn("start_line=121", res['continuation_hint'])
        self.assertIn("Line 001", res['content'])
        self.assertIn("Line 120", res['content'])
        self.assertNotIn("Line 121", res['content'])

        # 2. Window clamping: request 300 lines (exceeds max window of 150)
        res_clamp = read_file(self.user1, self.repo1.id, 'large_file.py', start_line=1, end_line=300)
        self.assertEqual(res_clamp['start_line'], 1)
        self.assertEqual(res_clamp['end_line'], 150)
        self.assertTrue(res_clamp['truncated'])
        self.assertIn("start_line=151", res_clamp['continuation_hint'])

        # 3. Middle window
        res_mid = read_file(self.user1, self.repo1.id, 'large_file.py', start_line=50, end_line=80)
        self.assertEqual(res_mid['start_line'], 50)
        self.assertEqual(res_mid['end_line'], 80)
        self.assertTrue(res_mid['truncated'])
        self.assertIn("Line 050", res_mid['content'])
        self.assertIn("Line 080", res_mid['content'])
        self.assertNotIn("Line 049", res_mid['content'])

        # 4. Character truncation (lines exceeding 8,000 characters total)
        long_line_file = self.repo1_dir / 'long_lines.txt'
        # 10 lines of 1,000 characters each = 10,000 chars
        long_line_file.write_text("".join([f"X" * 1000 + "\n" for _ in range(10)]), encoding='utf-8')

        res_long = read_file(self.user1, self.repo1.id, 'long_lines.txt', start_line=1, end_line=10)
        self.assertTrue(res_long['truncated'])
        self.assertTrue(len(res_long['content']) <= 8200)
        self.assertIn("[Content truncated at 8,000 character limit]", res_long['content'])

        # 5. Short file completely read
        short_file = self.repo1_dir / 'short.py'
        short_file.write_text("x = 1\ny = 2\n", encoding='utf-8')
        res_short = read_file(self.user1, self.repo1.id, 'short.py', start_line=1, end_line=10)
        self.assertEqual(res_short['start_line'], 1)
        self.assertEqual(res_short['end_line'], 2)
        self.assertFalse(res_short['truncated'])
        self.assertIsNone(res_short['continuation_hint'])

    # ─── Test 4: Path Traversal & Sensitive File Guardrails ────────────────────

    def test_read_file_blocks_path_traversal_and_sensitive_files(self):
        """
        Path traversal must raise SecurityException.
        Sensitive files (.env, .git, .pem, .sqlite3) must raise PermissionError.
        """
        # Directory traversal must fail with SecurityException
        with self.assertRaises(SecurityException):
            read_file(self.user1, self.repo1.id, '../outside.py')

        with self.assertRaises(SecurityException):
            read_file(self.user1, self.repo1.id, 'api/../../etc/passwd')

        # Traversal in execute_agent_tool must fail loud even when raise_errors=False
        with self.assertRaises(SecurityException):
            execute_agent_tool(
                self.user1,
                self.repo1.id,
                'read_file',
                {'file_path': '../escape.py'},
                raise_errors=False,
            )

        # Sensitive files must raise PermissionError
        sensitive_samples = [
            '.env',
            '.env.local',
            '.env.production',
            '.git/config',
            '.repomind_impact_cache.json',
            'secrets/id_rsa',
            'certs/private.pem',
            'database.sqlite3',
        ]

        for s_file in sensitive_samples:
            target = self.repo1_dir / s_file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("SECRET_KEY=12345\n", encoding='utf-8')

            with self.assertRaises(PermissionError, msg=f"Should block sensitive file: {s_file}"):
                read_file(self.user1, self.repo1.id, s_file)

        # In execute_agent_tool with raise_errors=False, PermissionError is caught and formatted
        err_res = execute_agent_tool(
            self.user1,
            self.repo1.id,
            'read_file',
            {'file_path': '.env'},
            raise_errors=False,
        )
        self.assertFalse(err_res['success'])
        self.assertEqual(err_res['tool_name'], 'read_file')
        self.assertIn("blocked for security", err_res['error'])

    # ─── Test 4b: AST-Bounded read_symbol Tool ────────────────────────────────

    def test_read_symbol_extracts_complete_function_and_method(self):
        """
        Verifies read_symbol extracts the exact lines of both a standalone function
        and a class method (ClassName.method_name and method_name), returning calls,
        start_line, end_line, and content.
        """
        # 1. Standalone function
        fn_res = read_symbol(self.user1, self.repo1.id, 'api/views.py', 'show_user')
        self.assertEqual(fn_res['file_path'], 'api/views.py')
        self.assertEqual(fn_res['symbol_name'], 'show_user')
        self.assertEqual(fn_res['symbol_type'], 'function')
        self.assertIsNone(fn_res['enclosing_class'])
        self.assertEqual(fn_res['start_line'], 2)
        self.assertEqual(fn_res['end_line'], 4)
        self.assertEqual(fn_res['line_count'], 3)
        self.assertIn('UserModel', fn_res['calls'])
        self.assertFalse(fn_res['truncated'])
        self.assertIn('def show_user():', fn_res['content'])
        self.assertIn('return u.get_id()', fn_res['content'])

        # 2. Class method using qualified ClassName.method_name
        m_res_qual = read_symbol(self.user1, self.repo1.id, 'api/models.py', 'UserModel.get_id')
        self.assertEqual(m_res_qual['file_path'], 'api/models.py')
        self.assertEqual(m_res_qual['symbol_name'], 'UserModel.get_id')
        self.assertEqual(m_res_qual['symbol_type'], 'method')
        self.assertEqual(m_res_qual['enclosing_class'], 'UserModel')
        self.assertEqual(m_res_qual['start_line'], 2)
        self.assertEqual(m_res_qual['end_line'], 3)
        self.assertEqual(m_res_qual['line_count'], 2)
        self.assertFalse(m_res_qual['truncated'])
        self.assertIn('def get_id(self):', m_res_qual['content'])
        self.assertIn('return 1', m_res_qual['content'])

        # 3. Class method using simple method_name
        m_res_simple = read_symbol(self.user1, self.repo1.id, 'api/models.py', 'get_id')
        self.assertEqual(m_res_simple['file_path'], 'api/models.py')
        self.assertEqual(m_res_simple['symbol_name'], 'UserModel.get_id')
        self.assertEqual(m_res_simple['symbol_type'], 'method')
        self.assertEqual(m_res_simple['enclosing_class'], 'UserModel')
        self.assertEqual(m_res_simple['start_line'], 2)
        self.assertEqual(m_res_simple['end_line'], 3)
        self.assertEqual(m_res_simple['content'], m_res_qual['content'])

        # 4. Entire class extraction
        cls_res = read_symbol(self.user1, self.repo1.id, 'api/models.py', 'UserModel')
        self.assertEqual(cls_res['file_path'], 'api/models.py')
        self.assertEqual(cls_res['symbol_name'], 'UserModel')
        self.assertEqual(cls_res['symbol_type'], 'class')
        self.assertIsNone(cls_res['enclosing_class'])
        self.assertEqual(cls_res['start_line'], 1)
        self.assertEqual(cls_res['end_line'], 3)
        self.assertEqual(cls_res['line_count'], 3)
        self.assertIn('class UserModel:', cls_res['content'])

        # 5. Dispatcher execution via execute_agent_tool
        disp_res = execute_agent_tool(
            self.user1,
            self.repo1.id,
            'read_symbol',
            {'file_path': 'api/views.py', 'symbol_name': 'show_user'},
        )
        self.assertTrue(disp_res['success'])
        self.assertEqual(disp_res['symbol_name'], 'show_user')
        self.assertEqual(disp_res['start_line'], 2)

    def test_read_symbol_missing_symbol_returns_available_symbols(self):
        """
        Verifies requesting a non-existent symbol raises ValueError (or returns a
        structured error via execute_agent_tool with raise_errors=False) containing
        available symbols in that file for LLM self-correction.
        """
        # Direct call raises ValueError listing available symbols
        with self.assertRaises(ValueError) as ctx:
            read_symbol(self.user1, self.repo1.id, 'api/models.py', 'non_existent_func')

        err_msg = str(ctx.exception)
        self.assertIn("non_existent_func", err_msg)
        self.assertIn("Available symbols:", err_msg)
        self.assertIn("UserModel", err_msg)

        # Dispatcher with raise_errors=False catches and returns error dictionary
        disp_err = execute_agent_tool(
            self.user1,
            self.repo1.id,
            'read_symbol',
            {'file_path': 'api/models.py', 'symbol_name': 'non_existent_func'},
            raise_errors=False,
        )
        self.assertFalse(disp_err['success'])
        self.assertEqual(disp_err['tool_name'], 'read_symbol')
        self.assertIn("Available symbols:", disp_err['error'])
        self.assertIn("UserModel", disp_err['error'])

        # Empty/invalid arguments raise ValueError
        with self.assertRaises(ValueError):
            read_symbol(self.user1, self.repo1.id, '', 'UserModel')

        with self.assertRaises(ValueError):
            read_symbol(self.user1, self.repo1.id, 'api/models.py', '')

    def test_read_symbol_enforces_tenant_and_path_security(self):
        """
        Verifies User B is blocked (Repository.DoesNotExist),
        '../' raises SecurityException, and '.env' raises PermissionError.
        """
        # 1. Tenant ownership violation raises Repository.DoesNotExist
        with self.assertRaises(Repository.DoesNotExist):
            read_symbol(self.user2, self.repo1.id, 'api/models.py', 'UserModel')

        with self.assertRaises(Repository.DoesNotExist):
            execute_agent_tool(
                self.user2,
                self.repo1.id,
                'read_symbol',
                {'file_path': 'api/models.py', 'symbol_name': 'UserModel'},
                raise_errors=False,
            )

        # 2. Path traversal raises SecurityException
        with self.assertRaises(SecurityException):
            read_symbol(self.user1, self.repo1.id, '../outside.py', 'foo')

        with self.assertRaises(SecurityException):
            read_symbol(self.user1, self.repo1.id, 'api/../../etc/passwd', 'foo')

        with self.assertRaises(SecurityException):
            execute_agent_tool(
                self.user1,
                self.repo1.id,
                'read_symbol',
                {'file_path': '../escape.py', 'symbol_name': 'foo'},
                raise_errors=False,
            )

        # 3. Sensitive configuration/credential files raise PermissionError
        env_path = self.repo1_dir / '.env'
        env_path.write_text("SECRET_KEY=supersecret\n", encoding='utf-8')

        with self.assertRaises(PermissionError):
            read_symbol(self.user1, self.repo1.id, '.env', 'SECRET_KEY')

        err_disp = execute_agent_tool(
            self.user1,
            self.repo1.id,
            'read_symbol',
            {'file_path': '.env', 'symbol_name': 'SECRET_KEY'},
            raise_errors=False,
        )
        self.assertFalse(err_disp['success'])
        self.assertIn("blocked for security", err_disp['error'])

        # Non-existent file raises FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            read_symbol(self.user1, self.repo1.id, 'api/nonexistent.py', 'foo')

    def test_read_symbol_harvests_citations_in_engine(self):
        """
        Verify _harvest_citations records file_path, start_line, end_line,
        and symbol_name for read_symbol observations.
        """
        state = AgentInvestigationState(query="What does show_user do?", repository_id=self.repo1.id)
        obs = {
            'file_path': 'api/views.py',
            'symbol_name': 'show_user',
            'symbol_type': 'function',
            'enclosing_class': None,
            'start_line': 2,
            'end_line': 4,
            'line_count': 3,
            'calls': ['UserModel'],
            'truncated': False,
            'content': 'def show_user():\n    return 1\n',
        }
        _harvest_citations('read_symbol', {'file_path': 'api/views.py', 'symbol_name': 'show_user'}, obs, state)

        self.assertIn('api/views.py', state.visited_files)
        self.assertEqual(len(state.evidence_citations), 1)
        citation = state.evidence_citations[0]
        self.assertEqual(citation['file_path'], 'api/views.py')
        self.assertEqual(citation['start_line'], 2)
        self.assertEqual(citation['end_line'], 4)
        self.assertEqual(citation['symbol_name'], 'show_user')
        self.assertEqual(citation['source_tool'], 'read_symbol')

    def test_read_symbol_truncation_safety_caps(self):
        """
        Verify read_symbol caps single-call output to 300 lines or 12,000 characters
        and sets continuation_hint pointing to read_file.
        """
        # Create a file with a 350-line function
        long_lines = ["def mega_function():\n"]
        for i in range(1, 350):
            long_lines.append(f"    val_{i} = {i} * 2\n")
        long_file = self.repo1_dir / 'api' / 'mega.py'
        long_file.write_text("".join(long_lines), encoding='utf-8')

        res = read_symbol(self.user1, self.repo1.id, 'api/mega.py', 'mega_function')
        self.assertEqual(res['symbol_name'], 'mega_function')
        self.assertEqual(res['start_line'], 1)
        self.assertEqual(res['end_line'], 300)
        self.assertEqual(res['line_count'], 300)
        self.assertTrue(res['truncated'])
        self.assertIsNotNone(res['continuation_hint'])
        self.assertIn('read_file', res['continuation_hint'])
        self.assertIn('start_line=301', res['continuation_hint'])

    # ─── Test 5: AST Symbol Extraction & Git History ──────────────────────────

    def test_get_file_symbols_and_git_history(self):
        """
        Verify get_file_symbols extracts functions, classes, and calls.
        Verify get_git_history returns commits with hashes, author, and changed files.
        """
        # 1. Test get_file_symbols
        code = (
            "class PaymentGateway:\n"
            "    def process_charge(self, amount):\n"
            "        return send_rpc(amount)\n"
            "\n"
            "def send_rpc(amount):\n"
            "    return True\n"
        )
        p_file = self.repo1_dir / 'api' / 'gateway.py'
        p_file.write_text(code, encoding='utf-8')

        sym_res = get_file_symbols(self.user1, self.repo1.id, 'api/gateway.py')
        self.assertEqual(sym_res['repository_id'], self.repo1.id)
        self.assertEqual(sym_res['file_path'], 'api/gateway.py')
        self.assertTrue(sym_res['syntax_valid'])
        self.assertEqual(sym_res['language'], 'python')

        # Check defined symbols
        self.assertIn('PaymentGateway', sym_res['defined_symbols'])
        self.assertIn('send_rpc', sym_res['defined_symbols'])

        # Check symbol definitions
        sym_names = {s['name']: s for s in sym_res['symbol_defs']}
        self.assertIn('PaymentGateway', sym_names)
        self.assertEqual(sym_names['PaymentGateway']['symbol_type'], 'class')
        self.assertIn('send_rpc', sym_names)
        self.assertEqual(sym_names['send_rpc']['symbol_type'], 'function')

        # 2. Test get_git_history
        self.git_repo.index.add(['api/gateway.py'])
        second_commit = self.git_repo.index.commit("Add PaymentGateway and send_rpc")

        # Global git history
        hist = get_git_history(self.user1, self.repo1.id, max_commits=5)
        self.assertEqual(hist['repository_id'], self.repo1.id)
        self.assertGreaterEqual(hist['total_retrieved'], 2)
        commits = hist['commits']
        self.assertEqual(commits[0]['message'], "Add PaymentGateway and send_rpc")
        self.assertEqual(commits[0]['author'], "Test Committer")
        self.assertIn('api/gateway.py', commits[0]['files_changed'])

        # Scoped git history for api/gateway.py
        scoped_hist = get_git_history(self.user1, self.repo1.id, file_path='api/gateway.py', max_commits=5)
        self.assertEqual(scoped_hist['scoped_file'], 'api/gateway.py')
        self.assertEqual(scoped_hist['total_retrieved'], 1)
        self.assertEqual(scoped_hist['commits'][0]['hash'], second_commit.hexsha[:8])

    # ─── Test 6: Repository Health Snapshot & Fallback ────────────────────────

    def test_get_repository_health_with_and_without_snapshot(self):
        """
        Verify get_repository_health returns existing snapshot data when present,
        and cleanly provides baseline scan metrics when no snapshot exists.
        """
        # 1. Existing snapshot
        RepositoryHealthSnapshot.objects.create(
            repository=self.repo1,
            commit_sha=self.first_commit.hexsha,
            overall_score=94.5,
            grade='A',
            component_scores={'maintainability': 95.0, 'complexity': 90.0},
            metrics_summary={'total_files': 2, 'total_loc': 40},
            findings_summary={'critical': 0, 'high': 0, 'total': 0},
            file_metrics=[{'file_path': 'api/views.py', 'score': 92.0}],
            ai_summary='Codebase in healthy condition.',
        )

        health_res = get_repository_health(self.user1, self.repo1.id)
        self.assertEqual(health_res['repository_id'], self.repo1.id)
        self.assertEqual(health_res['overall_score'], 94.5)
        self.assertEqual(health_res['grade'], 'A')
        self.assertEqual(health_res['component_scores']['maintainability'], 95.0)
        self.assertEqual(len(health_res['hotspots']), 1)
        self.assertEqual(health_res['hotspots'][0]['file_path'], 'api/views.py')
        self.assertEqual(health_res['ai_summary'], 'Codebase in healthy condition.')

        # 2. Fresh repo without existing snapshot
        repo2 = Repository.objects.create(
            name='beta-repo',
            owner='testcorp',
            url='https://github.com/testcorp/beta-repo',
            user=self.user1,
        )
        repo2_dir = settings.CLONED_REPOS_DIR / f"{repo2.owner}_{repo2.name}_{repo2.id}"
        repo2_dir.mkdir(parents=True, exist_ok=True)
        try:
            (repo2_dir / 'main.py').write_text("print('hello')\n", encoding='utf-8')
            health_fresh = get_repository_health(self.user1, repo2.id)
            self.assertEqual(health_fresh['repository_id'], repo2.id)
            self.assertIn('overall_score', health_fresh)
            self.assertIn('grade', health_fresh)
            self.assertIn('component_scores', health_fresh)
        finally:
            shutil.rmtree(repo2_dir, ignore_errors=True)

    # ─── Test 7: Repository Search Tool ───────────────────────────────────────

    def test_search_repository_tool(self):
        """
        Verify search_repository queries code chunks, strips raw embedding vectors,
        formats relevance scores, and clamps top_k safely.
        """
        CodeChunk.objects.create(
            repository=self.repo1,
            file_path='api/auth.py',
            symbol_name='verify_jwt',
            symbol_type='function',
            start_line=12,
            end_line=30,
            content='def verify_jwt(token):\n    """Verify token."""\n    return decode(token)\n',
        )
        CodeChunk.objects.create(
            repository=self.repo1,
            file_path='api/billing.py',
            symbol_name='create_invoice',
            symbol_type='function',
            start_line=1,
            end_line=20,
            content='def create_invoice(user, amount):\n    return Invoice(user=user, amount=amount)\n',
        )

        res = search_repository(self.user1, self.repo1.id, query='verify_jwt', top_k=5)
        self.assertEqual(res['repository_id'], self.repo1.id)
        self.assertEqual(res['query'], 'verify_jwt')
        self.assertGreaterEqual(res['total_results'], 1)

        first_match = res['results'][0]
        self.assertEqual(first_match['file_path'], 'api/auth.py')
        self.assertEqual(first_match['symbol_name'], 'verify_jwt')
        self.assertIn('def verify_jwt', first_match['content'])
        self.assertIn('score', first_match)
        # Verify no raw vectors or db ids leaked
        self.assertNotIn('embedding_vec', first_match)
        self.assertNotIn('id', first_match)

        # Clamping check: top_k > 8 is clamped to max 8
        res_clamped = search_repository(self.user1, self.repo1.id, query='invoice', top_k=50)
        self.assertLessEqual(len(res_clamped['results']), 8)

    # ─── Test 8: Dispatcher & Recoverable Error Handling ───────────────────────

    def test_execute_agent_tool_dispatcher_and_recoverable_error_formatting(self):
        """
        Verify execute_agent_tool successfully routes to tools, returns clean dictionaries,
        formats recoverable errors as {"success": False, "tool_name": ..., "error": ...}
        when raise_errors=False, and re-raises when raise_errors=True.
        """
        # 1. Successful execution
        res = execute_agent_tool(
            self.user1,
            self.repo1.id,
            'read_file',
            {'file_path': 'api/models.py', 'start_line': 1, 'end_line': 10},
            raise_errors=False,
        )
        self.assertTrue(res['success'])
        self.assertEqual(res['file_path'], 'api/models.py')
        self.assertIn('UserModel', res['content'])

        # 2. Impact tool dispatched via unified dispatcher
        impact_res = execute_agent_tool(
            self.user1,
            self.repo1.id,
            'list_impact_files',
            {},
            raise_errors=False,
        )
        self.assertTrue(impact_res['success'])
        self.assertIn('api/models.py', impact_res['files'])

        # 3. Recoverable error formatting (FileNotFoundError)
        err_res = execute_agent_tool(
            self.user1,
            self.repo1.id,
            'read_file',
            {'file_path': 'api/does_not_exist.py'},
            raise_errors=False,
        )
        self.assertFalse(err_res['success'])
        self.assertEqual(err_res['tool_name'], 'read_file')
        self.assertIn("does not exist", err_res['error'])

        # 4. Same error with raise_errors=True must raise
        with self.assertRaises(FileNotFoundError):
            execute_agent_tool(
                self.user1,
                self.repo1.id,
                'read_file',
                {'file_path': 'api/does_not_exist.py'},
                raise_errors=True,
            )

        # 5. Unknown tool raises ValueError immediately
        with self.assertRaises(ValueError):
            execute_agent_tool(
                self.user1,
                self.repo1.id,
                'unsupported_unknown_tool',
                {},
                raise_errors=False,
            )


# ─── Mock Response Helpers for Offline Engine Testing ─────────────────────────

def _make_mock_response(text: str = "", function_calls: Optional[List[Tuple[str, Dict[str, Any]]]] = None):
    from google.genai import types
    parts = []
    if text:
        parts.append(types.Part.from_text(text=text))
    if function_calls:
        for name, args in function_calls:
            parts.append(types.Part.from_function_call(name=name, args=args))
    content = types.Content(role='model', parts=parts)
    mock_candidate = MagicMock()
    mock_candidate.content = content
    mock_resp = MagicMock()
    mock_resp.candidates = [mock_candidate]
    mock_resp.text = text
    return mock_resp


# ─── Step 5.2 ReAct Engine Tests ──────────────────────────────────────────────

class ReActEngineTests(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(username='engine_owner', password='pw')
        self.user2 = User.objects.create_user(username='engine_intruder', password='pw')

        self.repo = Repository.objects.create(
            name='engine-repo',
            owner='testcorp',
            url='https://github.com/testcorp/engine-repo',
            user=self.user1,
        )

        self.repo_dir = settings.CLONED_REPOS_DIR / f"{self.repo.owner}_{self.repo.name}_{self.repo.id}"
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        self.git_repo = git.Repo.init(self.repo_dir)
        with self.git_repo.config_writer() as cw:
            cw.set_value("user", "name", "Engine Tester")
            cw.set_value("user", "email", "engine@testcorp.com")

        (self.repo_dir / 'api').mkdir(parents=True, exist_ok=True)
        (self.repo_dir / 'api' / 'models.py').write_text(
            "class UserModel:\n    def get_id(self):\n        return 1\n",
            encoding='utf-8',
        )
        (self.repo_dir / 'api' / 'views.py').write_text(
            "from api.models import UserModel\ndef show_user():\n    u = UserModel()\n    return u.get_id()\n",
            encoding='utf-8',
        )

        self.git_repo.index.add(['api/models.py', 'api/views.py'])
        self.first_commit = self.git_repo.index.commit("Initial models and views")

    def tearDown(self):
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)

    def test_engine_tenant_isolation(self):
        """
        Calling run_agent_investigation with an unauthorized user must immediately raise
        Repository.DoesNotExist before calling the LLM.
        """
        mock_client = MagicMock()
        with self.assertRaises(Repository.DoesNotExist):
            run_agent_investigation(
                user=self.user2,
                repository_id=self.repo.id,
                query="How does authentication work?",
                llm_client=mock_client,
            )
        mock_client.models.generate_content.assert_not_called()

    def test_engine_multi_step_react_loop_with_tool_chaining(self):
        """
        Simulate a 3-turn investigation:
        Turn 1: search_repository('UserModel')
        Turn 2: analyze_symbol_impact('api/models.py', 'UserModel')
        Turn 3: Final synthesis answer text.
        """
        CodeChunk.objects.create(
            repository=self.repo,
            file_path='api/models.py',
            symbol_name='UserModel',
            symbol_type='class',
            start_line=1,
            end_line=3,
            content='class UserModel:\n    def get_id(self):\n        return 1\n',
        )

        r1 = _make_mock_response(
            text="I will search for UserModel in the codebase.",
            function_calls=[('search_repository', {'query': 'UserModel'})],
        )
        r2 = _make_mock_response(
            text="UserModel was found. Now tracing its symbol impact across callers.",
            function_calls=[('analyze_symbol_impact', {'file_path': 'api/models.py', 'symbol_name': 'UserModel'})],
        )
        r3 = _make_mock_response(
            text="UserModel is defined in `api/models.py:L1-L3` and actively called in `api/views.py:L2`. Impact risk is minimal.",
            function_calls=[],
        )

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [r1, r2, r3]

        result = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Analyze UserModel and its callers",
            max_iterations=5,
            llm_client=mock_client,
        )

        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(result['investigation_trace']), 2)

        # Check step 1
        step1 = result['investigation_trace'][0]
        self.assertEqual(step1['tool_name'], 'search_repository')
        self.assertIn("search for UserModel", step1['thought'])
        self.assertFalse(step1['is_error'])

        # Check step 2
        step2 = result['investigation_trace'][1]
        self.assertEqual(step2['tool_name'], 'analyze_symbol_impact')
        self.assertIn("tracing its symbol impact", step2['thought'])
        self.assertFalse(step2['is_error'])

        # Check visited files and citations
        self.assertIn('api/models.py', result['visited_files'])
        self.assertGreater(len(result['evidence_citations']), 0)
        tools_in_citations = {c['source_tool'] for c in result['evidence_citations']}
        self.assertTrue('search_repository' in tools_in_citations or 'analyze_symbol_impact' in tools_in_citations)

        # Check final answer
        self.assertIn("UserModel is defined", result['answer'])

        # JSON serializable
        serialized = json.dumps(result)
        self.assertTrue(len(serialized) > 0)

    def test_engine_parallel_function_calls_in_single_turn(self):
        """
        Simulate Gemini returning two function calls in a single candidate turn.
        Both must be executed and returned in the following turn as function responses.
        """
        r1 = _make_mock_response(
            text="Reading models and retrieving commit history in parallel.",
            function_calls=[
                ('read_file', {'file_path': 'api/models.py', 'start_line': 1, 'end_line': 10}),
                ('get_git_history', {'max_commits': 2}),
            ],
        )
        r2 = _make_mock_response(
            text="Based on api/models.py and git history, the models were set up in the initial commit.",
            function_calls=[],
        )

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [r1, r2]

        result = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Inspect models and git history",
            max_iterations=5,
            llm_client=mock_client,
        )

        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(result['investigation_trace']), 2)
        trace_tools = [s['tool_name'] for s in result['investigation_trace']]
        self.assertEqual(trace_tools, ['read_file', 'get_git_history'])
        self.assertEqual(mock_client.models.generate_content.call_count, 2)

        # Verify the second call received Content with 2 function_response parts
        second_call_contents = mock_client.models.generate_content.call_args_list[1].kwargs['contents']
        last_turn = second_call_contents[-1]
        self.assertEqual(last_turn.role, 'user')
        self.assertEqual(len(last_turn.parts), 2)
        self.assertIsNotNone(last_turn.parts[0].function_response)
        self.assertIsNotNone(last_turn.parts[1].function_response)

    def test_engine_recoverable_tool_error_self_correction(self):
        """
        Simulate Gemini attempting to read a non-existent file on step 1, receiving
        the error observation, and self-correcting on step 2 to read the correct file.
        """
        r1 = _make_mock_response(
            text="Attempting to read nonexistent file.",
            function_calls=[('read_file', {'file_path': 'api/missing.py'})],
        )
        r2 = _make_mock_response(
            text="Missing file reported error. Reading api/models.py instead.",
            function_calls=[('read_file', {'file_path': 'api/models.py'})],
        )
        r3 = _make_mock_response(
            text="Successfully recovered and read UserModel definition.",
            function_calls=[],
        )

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [r1, r2, r3]

        result = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Read models",
            max_iterations=5,
            llm_client=mock_client,
        )

        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(result['investigation_trace']), 2)

        # Step 1 should be recorded as error
        step1 = result['investigation_trace'][0]
        self.assertTrue(step1['is_error'])
        self.assertFalse(step1['observation_summary']['success'])
        self.assertIn("does not exist", step1['observation_summary']['error'])

        # Step 2 should be successful recovery
        step2 = result['investigation_trace'][1]
        self.assertFalse(step2['is_error'])
        self.assertTrue(step2['observation_summary']['success'])

    def test_engine_duplicate_tool_call_guard(self):
        """
        Simulate Gemini calling the exact same tool with identical arguments twice.
        The duplicate guard must skip redundant re-execution and return a reminder observation.
        """
        r1 = _make_mock_response(
            text="Reading models.",
            function_calls=[('read_file', {'file_path': 'api/models.py'})],
        )
        r2 = _make_mock_response(
            text="Reading models again.",
            function_calls=[('read_file', {'file_path': 'api/models.py'})],
        )
        r3 = _make_mock_response(
            text="Done reading models.",
            function_calls=[],
        )

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [r1, r2, r3]

        result = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Read models",
            max_iterations=5,
            llm_client=mock_client,
        )

        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(result['investigation_trace']), 2)

        step2 = result['investigation_trace'][1]
        self.assertEqual(step2['observation_summary'].get('status'), 'duplicate_call_skipped')
        self.assertIn("already executed previously", step2['observation_summary'].get('message', ''))

    def test_engine_max_iterations_forced_synthesis(self):
        """
        Simulate Gemini continuously requesting tools up to max_iterations.
        Verify that when iteration limit is reached, a tool-free synthesis call is invoked
        with FORCED_SYNTHESIS_PROMPT and status is set to 'max_iterations_reached'.
        """
        r1 = _make_mock_response(
            text="Step 1 tool call.",
            function_calls=[('read_file', {'file_path': 'api/models.py'})],
        )
        r2 = _make_mock_response(
            text="Step 2 tool call.",
            function_calls=[('get_file_symbols', {'file_path': 'api/models.py'})],
        )
        # Forced synthesis call (3rd call)
        r_synth = _make_mock_response(
            text="Forced synthesis report: UserModel defines get_id() based on gathered evidence.",
            function_calls=[],
        )

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [r1, r2, r_synth]

        result = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Analyze models thoroughly",
            max_iterations=2,
            llm_client=mock_client,
        )

        self.assertEqual(result['status'], 'max_iterations_reached')
        self.assertEqual(result['summary']['total_iterations'], 2)
        self.assertEqual(len(result['investigation_trace']), 2)
        self.assertIn("Forced synthesis report", result['answer'])

        # Verify 3 calls were made to generate_content
        self.assertEqual(mock_client.models.generate_content.call_count, 3)

        # Check 3rd call config: tool-free (tools is None or not in config)
        synth_call = mock_client.models.generate_content.call_args_list[2]
        synth_config = synth_call.kwargs.get('config')
        self.assertIsNone(getattr(synth_config, 'tools', None))

        # Check 3rd call contents contains FORCED_SYNTHESIS_PROMPT
        synth_contents = synth_call.kwargs.get('contents')
        last_user_prompt = synth_contents[-1].parts[0].text
        self.assertIn("maximum allowed investigation iterations", last_user_prompt)

    # ─── Phase 5.5 Step 2 Router & Conversational Fast Path Tests ─────────────

    def test_intent_router_returns_investigate_when_no_history(self):
        """Turn 1 with empty or None chat_history always routes to INVESTIGATE."""
        self.assertEqual(classify_query_intent("Explain that in simple terms", chat_history=None), "INVESTIGATE")
        self.assertEqual(classify_query_intent("Explain that in simple terms", chat_history=[]), "INVESTIGATE")
        self.assertEqual(classify_query_intent("Write a unit test for that function", chat_history=[]), "INVESTIGATE")
        self.assertEqual(classify_query_intent("Where is auth defined?", chat_history=[]), "INVESTIGATE")

    def test_intent_router_detects_conversational_followup_vs_new_investigation(self):
        """Follow-up queries on existing history accurately classify into CONVERSATIONAL vs INVESTIGATE."""
        history = [
            {'role': 'user', 'content': 'Where is UserModel?'},
            {'role': 'model', 'content': 'UserModel is defined in api/models.py.'},
        ]
        conversational_queries = [
            "Explain that function in simple terms",
            "Write a unit test for the function you just found",
            "Summarize the risks above",
            "Can you explain that second file in simpler words?",
            "What did you mean by that return value?",
            "Can you clarify how that works?",
            "Thanks for finding that!",
            "Refactor that snippet to use list comprehension",
        ]
        for q in conversational_queries:
            intent = classify_query_intent(q, chat_history=history)
            self.assertEqual(intent, "CONVERSATIONAL", f"Query '{q}' should be classified as CONVERSATIONAL")

        investigate_queries = [
            "Now search for PaymentController and analyze its blast radius",
            "Where is auth defined?",
            "Find all callers of get_id",
            "What is the repository health score?",
            "Show me the recent git commits for api/views.py",
            "Analyze symbol impact of UserModel.get_id",
        ]
        for q in investigate_queries:
            intent = classify_query_intent(q, chat_history=history)
            self.assertEqual(intent, "INVESTIGATE", f"Query '{q}' should be classified as INVESTIGATE")

    def test_conversational_fast_path_executes_single_llm_call_without_tools(self):
        """
        When routed to CONVERSATIONAL, run_agent_investigation executes exactly 1 LLM call
        with zero tool executions, sets mode to 'conversational', preserves prior_citations,
        and enforces tenant isolation.
        """
        history = [
            {'role': 'user', 'content': 'Where is UserModel?'},
            {'role': 'model', 'content': 'UserModel is defined in api/models.py at lines 1-3.'},
        ]
        citations = [
            {
                'file_path': 'api/models.py',
                'start_line': 1,
                'end_line': 3,
                'symbol_name': 'UserModel',
                'source_tool': 'read_symbol',
            }
        ]

        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_mock_response(
            text="Here is a simple explanation: UserModel represents a user record."
        )

        result = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Explain that function in simple terms",
            chat_history=history,
            prior_citations=citations,
            llm_client=mock_client,
            route_mode="auto",
        )

        # Exactly 1 LLM call made
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

        # Tool-free configuration
        call_config = mock_client.models.generate_content.call_args.kwargs.get('config')
        self.assertIsNone(getattr(call_config, 'tools', None))

        # Check returned structure
        self.assertEqual(result['mode'], 'conversational')
        self.assertEqual(result['summary']['mode'], 'conversational')
        self.assertEqual(result['summary']['total_steps'], 0)
        self.assertEqual(result['summary']['total_iterations'], 1)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['investigation_trace'], [])
        self.assertEqual(result['tools_used'], [])
        self.assertEqual(result['evidence_citations'], citations)
        self.assertEqual(result['visited_files'], ['api/models.py'])
        self.assertIn("UserModel represents a user record", result['answer'])

        # Enforces tenant isolation upfront
        with self.assertRaises(Repository.DoesNotExist):
            run_agent_investigation(
                user=self.user2,
                repository_id=self.repo.id,
                query="Explain that in simpler words",
                chat_history=history,
                route_mode="conversational",
                llm_client=mock_client,
            )


# ─── Step 5.3 Agent API Endpoints & Session Integration Tests ────────────────

class AgentAPIEndpointsTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user1 = User.objects.create_user(username='api_owner', password='pw')
        self.user2 = User.objects.create_user(username='api_intruder', password='pw')

        self.repo = Repository.objects.create(
            name='api-repo',
            owner='testcorp',
            url='https://github.com/testcorp/api-repo',
            user=self.user1,
            status=Repository.Status.SUCCESS,
            is_indexed=True,
            index_status='indexed',
        )

        self.repo_dir = settings.CLONED_REPOS_DIR / f"{self.repo.owner}_{self.repo.name}_{self.repo.id}"
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        self.git_repo = git.Repo.init(self.repo_dir)
        with self.git_repo.config_writer() as cw:
            cw.set_value("user", "name", "API Tester")
            cw.set_value("user", "email", "api@testcorp.com")

        (self.repo_dir / 'api').mkdir(parents=True, exist_ok=True)
        (self.repo_dir / 'api' / 'models.py').write_text(
            "class UserModel:\n    def get_id(self):\n        return 1\n",
            encoding='utf-8',
        )

        self.git_repo.index.add(['api/models.py'])
        self.first_commit = self.git_repo.index.commit("Initial models commit")

        self.investigate_url = f'/api/repositories/{self.repo.id}/investigate/'
        self.chat_url = f'/api/repositories/{self.repo.id}/chat/'

    def tearDown(self):
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)

    def test_investigate_endpoint_requires_authentication(self):
        """Unauthenticated POST /api/repositories/<pk>/investigate/ returns HTTP 401."""
        response = self.client.post(self.investigate_url, {'query': 'Explain models'})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_investigate_endpoint_enforces_user_isolation(self):
        """Authenticated User B calling User A's repository returns HTTP 404."""
        self.client.force_authenticate(user=self.user2)
        response = self.client.post(self.investigate_url, {'query': 'Explain models'})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_investigate_endpoint_validates_empty_query(self):
        """Missing or whitespace-only query returns HTTP 400."""
        self.client.force_authenticate(user=self.user1)
        # Empty dict
        resp1 = self.client.post(self.investigate_url, {})
        self.assertEqual(resp1.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('query', resp1.data['error'])

        # Whitespace query
        resp2 = self.client.post(self.investigate_url, {'query': '   '})
        self.assertEqual(resp2.status_code, status.HTTP_400_BAD_REQUEST)

    @patch('agent.views.run_agent_investigation')
    def test_investigate_endpoint_end_to_end_and_session_persistence(self, mock_investigate):
        """
        POST /api/repositories/<pk>/investigate/ executes investigation, returns
        formatted dictionary, and persists ChatSession and ChatMessage instances.
        """
        self.client.force_authenticate(user=self.user1)

        mock_investigate.return_value = {
            'answer': 'UserModel is defined in api/models.py:L1.',
            'status': 'completed',
            'query': 'Where is UserModel?',
            'repository_id': self.repo.id,
            'evidence_citations': [
                {
                    'file_path': 'api/models.py',
                    'start_line': 1,
                    'end_line': 3,
                    'symbol_name': 'UserModel',
                    'source_tool': 'read_file',
                }
            ],
            'investigation_trace': [
                {
                    'step_number': 1,
                    'thought': 'Reading models.py',
                    'tool_name': 'read_file',
                    'tool_arguments': {'file_path': 'api/models.py'},
                    'observation_summary': {'content': 'class UserModel'},
                    'is_error': False,
                    'duration_ms': 10,
                }
            ],
            'visited_files': ['api/models.py'],
            'tools_used': ['read_file'],
            'summary': {
                'total_steps': 1,
                'status': 'completed',
            },
        }

        response = self.client.post(
            self.investigate_url,
            {'query': 'Where is UserModel?', 'include_trace': True},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data

        # Check response keys
        self.assertEqual(data['answer'], 'UserModel is defined in api/models.py:L1.')
        self.assertEqual(data['response'], 'UserModel is defined in api/models.py:L1.')
        self.assertEqual(data['status'], 'completed')
        self.assertEqual(data['repository_id'], self.repo.id)
        self.assertIn('session_id', data)
        self.assertEqual(len(data['evidence_citations']), 1)
        self.assertEqual(len(data['investigation_trace']), 1)
        self.assertIn('api/models.py', data['visited_files'])
        self.assertIn('read_file', data['tools_used'])
        self.assertEqual(data['summary']['total_steps'], 1)

        # Check database persistence
        session = ChatSession.objects.get(pk=data['session_id'])
        self.assertEqual(session.user, self.user1)
        self.assertEqual(session.repository, self.repo)

        messages = list(session.messages.order_by('created_at'))
        self.assertEqual(len(messages), 2)
        # User message
        self.assertEqual(messages[0].role, ChatMessage.ROLE_USER)
        self.assertEqual(messages[0].content, 'Where is UserModel?')
        # Assistant message
        self.assertEqual(messages[1].role, ChatMessage.ROLE_ASSISTANT)
        self.assertEqual(messages[1].content, 'UserModel is defined in api/models.py:L1.')
        self.assertEqual(len(messages[1].sources), 1)

    @patch('agent.views.run_agent_investigation')
    def test_investigate_endpoint_multi_turn_session_continuity(self, mock_investigate):
        """
        Follow-up request with existing session_id passes prior message history to run_agent_investigation.
        """
        self.client.force_authenticate(user=self.user1)

        # Pre-create session with 1 previous turn
        session = ChatSession.objects.create(
            user=self.user1,
            repository=self.repo,
            title="Model exploration",
        )
        ChatMessage.objects.create(session=session, role=ChatMessage.ROLE_USER, content="Hello")
        ChatMessage.objects.create(session=session, role=ChatMessage.ROLE_ASSISTANT, content="Hi, I am RepoMind.")

        mock_investigate.return_value = {
            'answer': 'Found get_id() in UserModel.',
            'status': 'completed',
            'query': 'What methods exist?',
            'repository_id': self.repo.id,
            'evidence_citations': [],
            'investigation_trace': [],
            'visited_files': [],
            'tools_used': [],
            'summary': {},
        }

        response = self.client.post(
            self.investigate_url,
            {
                'query': 'What methods exist?',
                'session_id': session.id,
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['session_id'], session.id)

        # Verify chat_history passed to run_agent_investigation contained the 2 prior turns
        mock_investigate.assert_called_once()
        passed_history = mock_investigate.call_args.kwargs['chat_history']
        self.assertEqual(len(passed_history), 2)
        self.assertEqual(passed_history[0], {'role': 'user', 'content': 'Hello'})
        self.assertEqual(passed_history[1], {'role': 'model', 'content': 'Hi, I am RepoMind.'})

        # Verify session now has 4 messages in DB (2 prior + 1 new user + 1 new assistant)
        self.assertEqual(session.messages.count(), 4)

    @patch('rag.services.handle_chat')
    @patch('agent.engine.run_agent_investigation')
    def test_chat_endpoint_agent_mode_toggle_and_legacy_compatibility(self, mock_agent_run, mock_handle_chat):
        """
        POST /api/repositories/<pk>/chat/:
        - Without agent_mode: delegates directly to legacy handle_chat.
        - With agent_mode=True: routes through agent investigation engine.
        """
        self.client.force_authenticate(user=self.user1)

        # 1. Legacy chat call (agent_mode=False or omitted)
        mock_handle_chat.return_value = {
            'session_id': 99,
            'title': 'Legacy Title',
            'message_id': 101,
            'answer': 'Legacy answer from RAG pipeline.',
            'sources': [],
        }

        resp_legacy = self.client.post(
            self.chat_url,
            {'message': 'Legacy question'},
            format='json',
        )

        self.assertEqual(resp_legacy.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_legacy.data['answer'], 'Legacy answer from RAG pipeline.')
        mock_handle_chat.assert_called_once()
        mock_agent_run.assert_not_called()

        # Reset mocks
        mock_handle_chat.reset_mock()
        mock_agent_run.reset_mock()

        # 2. Agent mode chat call (agent_mode=True)
        mock_agent_run.return_value = {
            'answer': 'Agent answer with deep reasoning.',
            'status': 'completed',
            'query': 'Agent question',
            'repository_id': self.repo.id,
            'evidence_citations': [{'file_path': 'api/models.py', 'start_line': 1, 'end_line': 3}],
            'investigation_trace': [{'step_number': 1, 'tool_name': 'search_repository'}],
            'visited_files': ['api/models.py'],
            'tools_used': ['search_repository'],
            'summary': {'total_steps': 1},
        }

        resp_agent = self.client.post(
            self.chat_url,
            {'message': 'Agent question', 'agent_mode': True, 'max_iterations': 6},
            format='json',
        )

        self.assertEqual(resp_agent.status_code, status.HTTP_200_OK)
        self.assertTrue(resp_agent.data['agent_mode'])
        self.assertEqual(resp_agent.data['answer'], 'Agent answer with deep reasoning.')
        self.assertEqual(len(resp_agent.data['evidence_citations']), 1)
        self.assertEqual(len(resp_agent.data['investigation_trace']), 1)
        mock_agent_run.assert_called_once()
        mock_handle_chat.assert_not_called()

    @patch('agent.engine._generate_with_fallback')
    def test_investigate_endpoint_conversational_followup_in_session(self, mock_generate):
        """
        Verifies a 2-turn API flow on POST /api/repositories/<pk>/investigate/
        Turn 1: Runs tool investigation, creates session and persists assistant message with citations.
        Turn 2: With session_id, sends a conversational follow-up that resolves via fast path,
                preserves prior citations, and persists assistant message.
        """
        self.client.force_authenticate(user=self.user1)

        # Mock responses for Turn 1 (ReAct investigation: tool call + final answer)
        turn1_step1 = _make_mock_response(
            text="Looking up UserModel",
            function_calls=[('read_symbol', {'file_path': 'api/models.py', 'symbol_name': 'UserModel'})],
        )
        turn1_step2 = _make_mock_response(
            text="UserModel is defined in api/models.py:L1-L3.",
            function_calls=[],
        )
        # Mock response for Turn 2 (Conversational fast path: single tool-free answer)
        turn2_resp = _make_mock_response(
            text="In simple terms, UserModel holds basic user info and returns ID 1.",
            function_calls=[],
        )
        mock_generate.side_effect = [turn1_step1, turn1_step2, turn2_resp]

        # ── Turn 1: Initial Investigation ──
        resp1 = self.client.post(
            self.investigate_url,
            {'query': 'Where is UserModel?'},
            format='json',
        )
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        session_id = resp1.data['session_id']
        self.assertEqual(resp1.data['mode'], 'investigate')
        self.assertEqual(len(resp1.data['evidence_citations']), 1)
        self.assertEqual(resp1.data['evidence_citations'][0]['file_path'], 'api/models.py')

        # Verify session has 2 messages (user + assistant)
        session = ChatSession.objects.get(pk=session_id)
        self.assertEqual(session.messages.count(), 2)
        turn1_assistant_msg = session.messages.filter(role=ChatMessage.ROLE_ASSISTANT).first()
        self.assertTrue(len(turn1_assistant_msg.sources) > 0)

        # ── Turn 2: Conversational Follow-up in same session ──
        resp2 = self.client.post(
            self.investigate_url,
            {
                'session_id': session_id,
                'query': 'Explain that in simpler words',
            },
            format='json',
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertEqual(resp2.data['session_id'], session_id)
        self.assertEqual(resp2.data['mode'], 'conversational')
        self.assertEqual(resp2.data['summary']['total_steps'], 0)
        self.assertIn("basic user info", resp2.data['answer'])

        # Prior citations must be preserved
        self.assertEqual(len(resp2.data['evidence_citations']), 1)
        self.assertEqual(resp2.data['evidence_citations'][0]['file_path'], 'api/models.py')

        # Session must now have 4 messages in DB
        self.assertEqual(session.messages.count(), 4)
        latest_msg = session.messages.order_by('-created_at').first()
        self.assertEqual(latest_msg.role, ChatMessage.ROLE_ASSISTANT)
        self.assertEqual(len(latest_msg.sources), 1)


# ─── Step 5.5 Step 3 Revision-Aware Semantic Cache Tests ───────────────────────

class SemanticCacheTests(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(username='cache_owner', password='pw')
        self.user2 = User.objects.create_user(username='cache_intruder', password='pw')

        self.repo = Repository.objects.create(
            name='cache-repo',
            owner='cachecorp',
            url='https://github.com/cachecorp/cache-repo',
            user=self.user1,
        )

        self.repo_dir = settings.CLONED_REPOS_DIR / f"{self.repo.owner}_{self.repo.name}_{self.repo.id}"
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        self.git_repo = git.Repo.init(self.repo_dir)
        with self.git_repo.config_writer() as cw:
            cw.set_value("user", "name", "Cache Tester")
            cw.set_value("user", "email", "cache@testcorp.com")

        (self.repo_dir / 'api').mkdir(parents=True, exist_ok=True)
        (self.repo_dir / 'api' / 'models.py').write_text(
            "class UserModel:\n    def get_id(self):\n        return 1\n",
            encoding='utf-8',
        )
        self.git_repo.index.add(['api/models.py'])
        self.git_repo.index.commit("Initial commit")

        self.client = APIClient()
        self.investigate_url = f'/api/repositories/{self.repo.id}/investigate/'
        self.chat_url = f'/api/repositories/{self.repo.id}/chat/'

    def tearDown(self):
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)

    def test_semantic_cache_exact_match_hit_skips_llm(self):
        """
        1st call executes ReAct agent loop and stores response in semantic cache.
        2nd identical call (even with leading/trailing spaces & varying case)
        immediately returns cached payload with cache_hit=True, hit_count=1, and 0 LLM calls.
        """
        r1 = _make_mock_response(
            text="UserModel is defined in api/models.py:L1-L3.",
            function_calls=[],
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = r1

        # Call 1: Cache Miss -> Runs LLM
        res1 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Where is UserModel defined?",
            llm_client=mock_client,
        )
        self.assertFalse(res1['cache_hit'])
        self.assertEqual(res1['status'], 'completed')
        self.assertEqual(res1['answer'], "UserModel is defined in api/models.py:L1-L3.")
        self.assertTrue(len(res1['repo_revision']) > 0)
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

        # Verify entry in AgentSemanticCache table
        entries = AgentSemanticCache.objects.filter(repository=self.repo)
        self.assertEqual(entries.count(), 1)
        cache_entry = entries.first()
        self.assertEqual(cache_entry.hit_count, 0)
        self.assertEqual(cache_entry.repo_revision, res1['repo_revision'])

        # Call 2: Exact Match -> Cache Hit (0 additional LLM calls)
        res2 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="  WHERE IS USERMODEL DEFINED?  ",
            llm_client=mock_client,
        )
        self.assertTrue(res2['cache_hit'])
        self.assertEqual(res2['mode'], 'semantic_cache')
        self.assertEqual(res2['answer'], "UserModel is defined in api/models.py:L1-L3.")
        self.assertEqual(res2['repo_revision'], res1['repo_revision'])
        self.assertEqual(res2['summary']['cache_hit'], True)
        # LLM client must NOT have been called a 2nd time
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

        # Hit count in DB must be incremented to 1
        cache_entry.refresh_from_db()
        self.assertEqual(cache_entry.hit_count, 1)

    def test_semantic_cache_vector_similarity_hit_skips_llm(self):
        """
        A query with slight phrasing variation whose embedding cosine similarity >= 0.92
        hits the semantic cache Tier 2 and avoids spinning up the LLM.
        """
        def deterministic_embed(q: str) -> List[float]:
            # Simple 2D vector: queries about UserModel have high component in dim 0
            if "usermodel" in q.lower():
                return [0.99, 0.05]
            return [0.05, 0.99]

        r1 = _make_mock_response(
            text="Found UserModel definition in api/models.py.",
            function_calls=[],
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = r1

        # Seed cache via first investigation
        res1 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Find the UserModel definition",
            embed_fn=deterministic_embed,
            llm_client=mock_client,
        )
        self.assertFalse(res1['cache_hit'])
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

        # Call with different phrasing: "Where can I locate UserModel"
        res2 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Where can I locate UserModel",
            similarity_threshold=0.90,
            embed_fn=deterministic_embed,
            llm_client=mock_client,
        )
        self.assertTrue(res2['cache_hit'])
        self.assertEqual(res2['mode'], 'semantic_cache')
        self.assertEqual(res2['answer'], "Found UserModel definition in api/models.py.")
        self.assertGreaterEqual(res2.get('cache_similarity', 0.0), 0.90)
        # No additional LLM call
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

    def test_semantic_cache_auto_invalidates_on_file_modification(self):
        """
        When source code in the repository is modified, get_repository_revision returns
        a new revision hash. The cache lookup for the new revision misses, and the
        agent re-executes against the fresh codebase state.
        """
        r1 = _make_mock_response(
            text="UserModel returns ID 1.",
            function_calls=[],
        )
        r2 = _make_mock_response(
            text="UserModel was updated and now returns ID 2.",
            function_calls=[],
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [r1, r2]

        # Call 1 on initial revision
        res1 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="What does UserModel do?",
            llm_client=mock_client,
        )
        rev1 = res1['repo_revision']
        self.assertFalse(res1['cache_hit'])
        self.assertEqual(res1['answer'], "UserModel returns ID 1.")
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

        # Confirm exact hit on current revision
        res_hit = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="What does UserModel do?",
            llm_client=mock_client,
        )
        self.assertTrue(res_hit['cache_hit'])
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

        # Modify file on disk -> Content-based revision changes
        (self.repo_dir / 'api' / 'models.py').write_text(
            "class UserModel:\n    def get_id(self):\n        return 2\n",
            encoding='utf-8',
        )

        rev2 = get_repository_revision(self.repo_dir)
        self.assertNotEqual(rev1, rev2)

        # Call 2 on new revision -> Cache Miss because revision is different
        res2 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="What does UserModel do?",
            llm_client=mock_client,
        )
        self.assertFalse(res2['cache_hit'])
        self.assertEqual(res2['repo_revision'], rev2)
        self.assertEqual(res2['answer'], "UserModel was updated and now returns ID 2.")
        self.assertEqual(mock_client.models.generate_content.call_count, 2)

    def test_semantic_cache_enforces_tenant_isolation(self):
        """
        User B cannot access User A's cached queries or repository.
        _resolve_authenticated_repo raises Repository.DoesNotExist upfront before any cache query.
        """
        # Populate cache for user1
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_mock_response(
            text="Sensitive data answer",
            function_calls=[],
        )
        res = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Show sensitive models",
            llm_client=mock_client,
        )
        self.assertEqual(res['status'], 'completed')

        # User 2 attempts to query repo -> raises Repository.DoesNotExist upfront
        with self.assertRaises(Repository.DoesNotExist):
            run_agent_investigation(
                user=self.user2,
                repository_id=self.repo.id,
                query="Show sensitive models",
                llm_client=mock_client,
            )

        # Via API: User 2 gets HTTP 404
        self.client.force_authenticate(user=self.user2)
        resp = self.client.post(
            self.investigate_url,
            {'query': 'Show sensitive models'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_use_cache_false_bypasses_cache(self):
        """
        Passing use_cache=False bypasses cache lookup and forces a fresh investigation,
        even if an exact match exists in the cache for the current revision.
        """
        r1 = _make_mock_response(text="Answer 1", function_calls=[])
        r2 = _make_mock_response(text="Answer 2 fresh", function_calls=[])
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [r1, r2]

        # Call 1: fills cache
        res1 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Bypass test query",
            llm_client=mock_client,
        )
        self.assertFalse(res1['cache_hit'])
        self.assertEqual(res1['answer'], "Answer 1")
        self.assertEqual(mock_client.models.generate_content.call_count, 1)

        # Call 2 with use_cache=False: forces fresh LLM call
        res2 = run_agent_investigation(
            user=self.user1,
            repository_id=self.repo.id,
            query="Bypass test query",
            use_cache=False,
            llm_client=mock_client,
        )
        self.assertFalse(res2['cache_hit'])
        self.assertEqual(res2['answer'], "Answer 2 fresh")
        self.assertEqual(mock_client.models.generate_content.call_count, 2)

    @patch('agent.engine._generate_with_fallback')
    def test_investigate_endpoint_semantic_cache_and_bypass_flag(self, mock_generate):
        """
        API endpoint POST /api/repositories/<pk>/investigate/ respects semantic caching:
        - 1st call: returns cache_hit=False and repo_revision.
        - 2nd call: returns cache_hit=True, mode='semantic_cache', 0 LLM calls.
        - 3rd call with use_cache=False: bypasses cache and calls LLM.
        """
        self.client.force_authenticate(user=self.user1)

        r1 = _make_mock_response(text="Endpoint Answer 1", function_calls=[])
        r2 = _make_mock_response(text="Endpoint Answer 2", function_calls=[])
        mock_generate.side_effect = [r1, r2]

        # Turn 1: Miss
        resp1 = self.client.post(
            self.investigate_url,
            {'query': 'API Cache Query'},
            format='json',
        )
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        self.assertFalse(resp1.data['cache_hit'])
        self.assertTrue(len(resp1.data['repo_revision']) > 0)
        self.assertEqual(resp1.data['answer'], "Endpoint Answer 1")
        self.assertEqual(mock_generate.call_count, 1)

        # Turn 2: Hit
        resp2 = self.client.post(
            self.investigate_url,
            {'query': 'API Cache Query'},
            format='json',
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertTrue(resp2.data['cache_hit'])
        self.assertEqual(resp2.data['mode'], 'semantic_cache')
        self.assertEqual(resp2.data['answer'], "Endpoint Answer 1")
        self.assertEqual(mock_generate.call_count, 1)  # No new LLM call!

        # Turn 3: Bypass
        resp3 = self.client.post(
            self.investigate_url,
            {'query': 'API Cache Query', 'use_cache': False},
            format='json',
        )
        self.assertEqual(resp3.status_code, status.HTTP_200_OK)
        self.assertFalse(resp3.data['cache_hit'])
        self.assertEqual(resp3.data['answer'], "Endpoint Answer 2")
        self.assertEqual(mock_generate.call_count, 2)

    @patch('agent.engine._generate_with_fallback')
    def test_chat_endpoint_agent_mode_semantic_cache(self, mock_generate):
        """
        POST /api/repositories/<pk>/chat/ with agent_mode=True integrates with semantic cache.
        Second identical agent query hits the cache with cache_hit=True.
        """
        self.client.force_authenticate(user=self.user1)

        r1 = _make_mock_response(text="Chat Agent Answer", function_calls=[])
        mock_generate.side_effect = [r1]

        # 1st call
        resp1 = self.client.post(
            self.chat_url,
            {'message': 'Chat agent question', 'agent_mode': True},
            format='json',
        )
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        self.assertFalse(resp1.data['cache_hit'])
        self.assertEqual(resp1.data['answer'], "Chat Agent Answer")
        self.assertEqual(mock_generate.call_count, 1)

        # 2nd call: Cache hit
        resp2 = self.client.post(
            self.chat_url,
            {'message': 'Chat agent question', 'agent_mode': True},
            format='json',
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertTrue(resp2.data['cache_hit'])
        self.assertEqual(resp2.data['mode'], 'semantic_cache')
        self.assertEqual(resp2.data['answer'], "Chat Agent Answer")
        self.assertEqual(mock_generate.call_count, 1)




