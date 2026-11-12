"""
Test Suite for Phase 4 Impact Analysis.

Covers:
- Path traversal prevention & security checks
- Python & JS/TS import resolution
- Graph direction (forward dependency vs reverse dependent traversal)
- Direct, transitive, and circular dependency handling
- Explainable risk calculation
- Cache invalidation
- Repository isolation and ownership enforcement
- API endpoints (files list & impact analysis)
"""

import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock
import git

from django.test import TestCase
from django.contrib.auth.models import User
from rest_framework.test import APIClient
from rest_framework import status

from repositories.models import Repository
from .resolver import (
    validate_safe_path,
    resolve_python_import,
    resolve_js_ts_import,
    SecurityException,
)
from .parser import parse_python_file, parse_jsts_file
from dataclasses import asdict
from .graph import (
    build_dependency_graph,
    get_repository_revision,
    RepositoryDependencyGraph,
    CACHE_FILENAME,
    CACHE_SCHEMA_VERSION,
)
from .analyzer import analyze_file_impact, analyze_multi_file_impact, analyze_symbol_impact
from .tools import (
    list_impact_files,
    analyze_file_impact_tool,
    analyze_multi_file_impact_tool,
    analyze_symbol_impact_tool,
    execute_impact_tool,
    IMPACT_AGENT_TOOL_SCHEMAS,
)


class ImpactResolverTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.base_dir = Path(self.temp_dir)

        # Create sample repo layout
        (self.base_dir / 'api').mkdir()
        (self.base_dir / 'api' / 'models.py').write_text("class User: pass\n")
        (self.base_dir / 'api' / 'views.py').write_text("from .models import User\n")

        (self.base_dir / 'frontend').mkdir()
        (self.base_dir / 'frontend' / 'Button.tsx').write_text("export const Button = () => null;\n")
        (self.base_dir / 'frontend' / 'App.tsx').write_text("import { Button } from './Button';\n")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_validate_safe_path_valid(self):
        path = validate_safe_path(self.base_dir, 'api/models.py')
        self.assertEqual(path, (self.base_dir / 'api' / 'models.py').resolve())

    def test_validate_safe_path_traversal(self):
        with self.assertRaises(SecurityException):
            validate_safe_path(self.base_dir, '../outside.py')

        with self.assertRaises(SecurityException):
            validate_safe_path(self.base_dir, 'api/../../outside.py')

    def test_validate_safe_path_null_byte(self):
        with self.assertRaises(SecurityException):
            validate_safe_path(self.base_dir, 'api/models.py\x00.exe')

    def test_validate_safe_path_nonexistent(self):
        with self.assertRaises(FileNotFoundError):
            validate_safe_path(self.base_dir, 'api/ghost.py')

    def test_resolve_python_relative_import(self):
        all_files = {'api/models.py', 'api/views.py'}
        resolved = resolve_python_import(
            module_name='models',
            importing_file_rel='api/views.py',
            base_dir=self.base_dir,
            level=1,
            all_repo_files=all_files,
        )
        self.assertEqual(resolved, 'api/models.py')

    def test_resolve_python_external_package(self):
        all_files = {'api/models.py', 'api/views.py'}
        resolved = resolve_python_import(
            module_name='django.db',
            importing_file_rel='api/models.py',
            base_dir=self.base_dir,
            level=0,
            all_repo_files=all_files,
        )
        self.assertIsNone(resolved)

    def test_resolve_js_ts_relative_import(self):
        all_files = {'frontend/Button.tsx', 'frontend/App.tsx'}
        resolved = resolve_js_ts_import(
            import_path='./Button',
            importing_file_rel='frontend/App.tsx',
            base_dir=self.base_dir,
            all_repo_files=all_files,
        )
        self.assertEqual(resolved, 'frontend/Button.tsx')

    def test_resolve_js_ts_external_package(self):
        all_files = {'frontend/App.tsx'}
        resolved = resolve_js_ts_import(
            import_path='react',
            importing_file_rel='frontend/App.tsx',
            base_dir=self.base_dir,
            all_repo_files=all_files,
        )
        self.assertIsNone(resolved)


class ImpactParserTests(TestCase):
    def test_parse_python_file(self):
        code = (
            "from .models import User, Order\n"
            "import os\n\n"
            "def handle_order():\n"
            "    u = User()\n"
            "    return u\n"
        )
        res = parse_python_file('api/views.py', code)
        self.assertTrue(res.syntax_valid)
        self.assertIn('handle_order', res.defined_symbols)
        self.assertIn('User', res.referenced_symbols)
        self.assertEqual(len(res.raw_imports), 2)

    def test_parse_python_syntax_error(self):
        code = "def bad_syntax(:"
        res = parse_python_file('api/bad.py', code)
        self.assertFalse(res.syntax_valid)
        self.assertTrue(len(res.error_message) > 0)

    def test_parse_jsts_file(self):
        code = (
            "import React from 'react';\n"
            "import { UserCard } from './UserCard';\n"
            "export const Profile = () => { return <UserCard />; };\n"
        )
        res = parse_jsts_file('src/Profile.tsx', code)
        self.assertTrue(res.syntax_valid)
        self.assertIn('Profile', res.defined_symbols)
        self.assertTrue(any(i.source_module == './UserCard' for i in res.raw_imports))


class ImpactGraphAndAnalyzerTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.base_dir = Path(self.temp_dir)

        # Create multi-tiered dependency chain:
        # C -> B -> A (C imports B, B imports A)
        # Therefore, if A changes:
        # Direct dependent: B
        # Transitive dependent: C (depth 2, path A -> B -> C)
        (self.base_dir / 'models.py').write_text("class Entity: pass\n")
        (self.base_dir / 'views.py').write_text("from .models import Entity\ndef get_entity(): pass\n")
        (self.base_dir / 'urls.py').write_text("from .views import get_entity\nurlpatterns = []\n")
        (self.base_dir / 'isolated.py').write_text("print('lone module')\n")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_graph_direction_and_reverse_traversal(self):
        graph = build_dependency_graph(repo_id=1, repo_dir=self.base_dir, force_rebuild=True)

        # Forward check: views.py depends on models.py
        fwd_targets = [e.target_file for e in graph.forward_graph.get('views.py', [])]
        self.assertIn('models.py', fwd_targets)

        # Reverse check: models.py is depended on by views.py
        rev_dependents = [e.dependent_file for e in graph.reverse_graph.get('models.py', [])]
        self.assertIn('views.py', rev_dependents)

        # Impact analysis on models.py
        impact = analyze_file_impact(graph, 'models.py')

        # Direct dependent: views.py
        direct_files = [d['file_path'] for d in impact['direct_dependents']]
        self.assertIn('views.py', direct_files)

        # Transitive dependent: urls.py at depth 2
        trans_files = [t['file_path'] for t in impact['transitive_dependents']]
        self.assertIn('urls.py', trans_files)
        trans_url = next(t for t in impact['transitive_dependents'] if t['file_path'] == 'urls.py')
        self.assertEqual(trans_url['depth'], 2)
        self.assertEqual(trans_url['dependency_path'], ['models.py', 'views.py', 'urls.py'])

    def test_circular_dependency_handling(self):
        # Create circular dependency: A -> B -> A
        (self.base_dir / 'circle_a.py').write_text("from .circle_b import b_fn\ndef a_fn(): pass\n")
        (self.base_dir / 'circle_b.py').write_text("from .circle_a import a_fn\ndef b_fn(): pass\n")

        graph = build_dependency_graph(repo_id=1, repo_dir=self.base_dir, force_rebuild=True)
        # Must not hang or crash on recursion
        impact = analyze_file_impact(graph, 'circle_a.py')
        self.assertIsNotNone(impact)
        self.assertTrue(len(impact['cycles_detected']) > 0)

    def test_risk_calculation_factors(self):
        graph = build_dependency_graph(repo_id=1, repo_dir=self.base_dir, force_rebuild=True)

        # models.py has 2 dependents across depth 2
        impact_models = analyze_file_impact(graph, 'models.py')
        self.assertIn(impact_models['risk_assessment']['level'], ['LOW', 'MEDIUM', 'HIGH'])
        self.assertTrue(len(impact_models['risk_assessment']['reasons']) > 0)
        self.assertTrue(impact_models['risk_assessment']['factors']['direct_dependent_count'] >= 1)

        # isolated.py has 0 dependents -> LOW risk
        impact_isolated = analyze_file_impact(graph, 'isolated.py')
        self.assertEqual(impact_isolated['risk_assessment']['level'], 'LOW')
        self.assertEqual(impact_isolated['summary']['total_affected_files'], 0)


class MultiFileImpactAnalyzerTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.base_dir = Path(self.temp_dir)

        # Layout for disjoint test:
        # mod_a.py <- dep_a.py
        # mod_b.py <- dep_b.py
        (self.base_dir / 'mod_a.py').write_text("def fn_a(): pass\n")
        (self.base_dir / 'dep_a.py').write_text("from .mod_a import fn_a\n")
        (self.base_dir / 'mod_b.py').write_text("def fn_b(): pass\n")
        (self.base_dir / 'dep_b.py').write_text("from .mod_b import fn_b\n")

        # Layout for shared dependent test:
        # auth.py and schema.py <- service.py <- router.py
        (self.base_dir / 'auth.py').write_text("def verify(): pass\n")
        (self.base_dir / 'schema.py').write_text("class Payload: pass\n")
        (self.base_dir / 'service.py').write_text("from .auth import verify\nfrom .schema import Payload\n")
        (self.base_dir / 'router.py').write_text("from .service import verify\n")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_multi_file_impact_disjoint(self):
        graph = build_dependency_graph(repo_id=1, repo_dir=self.base_dir, force_rebuild=True)
        res = analyze_multi_file_impact(graph, ['mod_a.py', 'mod_b.py'])

        # Both targets analyzed
        self.assertEqual(res['target_files'], ['mod_a.py', 'mod_b.py'])
        self.assertEqual(res['summary']['target_file_count'], 2)
        self.assertEqual(res['summary']['total_affected_files'], 2)

        affected_files = [d['file_path'] for d in res['direct_dependents']]
        self.assertIn('dep_a.py', affected_files)
        self.assertIn('dep_b.py', affected_files)

        # Disjoint verification: no convergence hubs
        self.assertEqual(len(res['convergence_hubs']), 0)
        dep_a_entry = next(d for d in res['direct_dependents'] if d['file_path'] == 'dep_a.py')
        dep_b_entry = next(d for d in res['direct_dependents'] if d['file_path'] == 'dep_b.py')
        self.assertEqual(dep_a_entry['impacted_by'], ['mod_a.py'])
        self.assertFalse(dep_a_entry['is_convergence_hub'])
        self.assertEqual(dep_b_entry['impacted_by'], ['mod_b.py'])
        self.assertFalse(dep_b_entry['is_convergence_hub'])

        # Paths are disjoint
        self.assertIn(['mod_a.py', 'dep_a.py'], res['dependency_paths'])
        self.assertIn(['mod_b.py', 'dep_b.py'], res['dependency_paths'])

    def test_multi_file_impact_shared_dependent(self):
        graph = build_dependency_graph(repo_id=1, repo_dir=self.base_dir, force_rebuild=True)
        res = analyze_multi_file_impact(graph, ['auth.py', 'schema.py'])

        # service.py directly imports BOTH auth.py and schema.py
        # It must appear exactly ONCE in direct_dependents (deduplicated)
        direct_files = [d['file_path'] for d in res['direct_dependents']]
        self.assertEqual(direct_files.count('service.py'), 1)

        service_entry = next(d for d in res['direct_dependents'] if d['file_path'] == 'service.py')
        self.assertTrue(service_entry['is_convergence_hub'])
        self.assertEqual(sorted(service_entry['impacted_by']), ['auth.py', 'schema.py'])

        # router.py transitively imports service.py
        # It must appear exactly ONCE in transitive_dependents
        trans_files = [t['file_path'] for t in res['transitive_dependents']]
        self.assertEqual(trans_files.count('router.py'), 1)

        router_entry = next(t for t in res['transitive_dependents'] if t['file_path'] == 'router.py')
        self.assertTrue(router_entry['is_convergence_hub'])
        self.assertEqual(sorted(router_entry['impacted_by']), ['auth.py', 'schema.py'])
        self.assertEqual(router_entry['depth'], 2)

        # Convergence hubs list must contain both service.py and router.py
        conv_hub_files = [c['file_path'] for c in res['convergence_hubs']]
        self.assertIn('service.py', conv_hub_files)
        self.assertIn('router.py', conv_hub_files)
        self.assertEqual(res['summary']['convergence_hub_count'], 2)

        # Risk score must reward/penalize convergence hubs
        self.assertTrue(any('convergence hub' in r for r in res['risk_assessment']['reasons']))
        self.assertEqual(res['risk_assessment']['factors']['convergence_hub_count'], 2)


class ImpactApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user1 = User.objects.create_user(username='user1', password='password123')
        self.user2 = User.objects.create_user(username='user2', password='password123')

        self.repo = Repository.objects.create(
            user=self.user1,
            url='https://github.com/user1/test-repo',
            owner='user1',
            name='test-repo',
            status=Repository.Status.SUCCESS,
        )

        # Create actual cloned folder for this test repo
        from django.conf import settings
        self.repo_dir = settings.CLONED_REPOS_DIR / f"{self.repo.owner}_{self.repo.name}_{self.repo.id}"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        (self.repo_dir / 'service.py').write_text("def run(): pass\n")
        (self.repo_dir / 'main.py').write_text("from .service import run\nrun()\n")

    def tearDown(self):
        if self.repo_dir.exists():
            shutil.rmtree(self.repo_dir, ignore_errors=True)

    def test_unauthenticated_request_rejected(self):
        res = self.client.get(f'/api/repositories/{self.repo.id}/impact/files/')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_repository_isolation_enforced(self):
        # User 2 should NOT be able to access User 1's repository impact
        self.client.force_authenticate(user=self.user2)
        res = self.client.get(f'/api/repositories/{self.repo.id}/impact/files/')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

        res_post = self.client.post(
            f'/api/repositories/{self.repo.id}/impact/',
            {'file_path': 'service.py'},
            format='json',
        )
        self.assertEqual(res_post.status_code, status.HTTP_404_NOT_FOUND)

    def test_path_traversal_rejected(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            f'/api/repositories/{self.repo.id}/impact/',
            {'file_path': '../../etc/passwd'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Security violation', res.data['error'])

    def test_impact_files_endpoint_success(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.get(f'/api/repositories/{self.repo.id}/impact/files/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('service.py', res.data['files'])
        self.assertIn('main.py', res.data['files'])

    def test_impact_analysis_endpoint_success(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            f'/api/repositories/{self.repo.id}/impact/',
            {'file_path': 'service.py'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['target_file'], 'service.py')
        self.assertEqual(res.data['summary']['direct_dependent_count'], 1)
        self.assertEqual(res.data['direct_dependents'][0]['file_path'], 'main.py')
        self.assertIn('risk_assessment', res.data)
        self.assertIn('ai_advisory', res.data)

    def test_multi_file_api_backward_compatibility(self):
        """Sending single file_path returns the exact legacy response schema."""
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            f'/api/repositories/{self.repo.id}/impact/',
            {'file_path': 'service.py'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        # Verify exact legacy schema keys
        expected_keys = {
            'target_file',
            'repository_id',
            'revision',
            'target_metadata',
            'summary',
            'risk_assessment',
            'direct_dependents',
            'transitive_dependents',
            'dependency_paths',
            'cycles_detected',
            'dependency_tree',
            'limitations',
            'ai_advisory',
        }
        self.assertTrue(expected_keys.issubset(set(res.data.keys())))
        self.assertEqual(res.data['target_file'], 'service.py')
        self.assertEqual(res.data['summary']['direct_dependent_count'], 1)
        self.assertEqual(res.data['direct_dependents'][0]['file_path'], 'main.py')

    def test_multi_file_api_endpoint_success(self):
        """Sending file_paths list returns composite multi-file response schema."""
        self.client.force_authenticate(user=self.user1)
        (self.repo_dir / 'helper.py').write_text("def help_fn(): pass\n")
        (self.repo_dir / 'consumer.py').write_text("from .service import run\nfrom .helper import help_fn\n")

        res = self.client.post(
            f'/api/repositories/{self.repo.id}/impact/',
            {'file_paths': ['service.py', 'helper.py']},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['target_files'], ['service.py', 'helper.py'])
        self.assertIn('convergence_hubs', res.data)
        self.assertIn('consumer.py', [c['file_path'] for c in res.data['convergence_hubs']])
        self.assertEqual(res.data['summary']['target_file_count'], 2)

    def test_multi_file_api_path_traversal_rejected(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            f'/api/repositories/{self.repo.id}/impact/',
            {'file_paths': ['service.py', '../../etc/passwd']},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Security violation', res.data['error'])

    def test_multi_file_api_empty_list_rejected(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            f'/api/repositories/{self.repo.id}/impact/',
            {'file_paths': []},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('non-empty list', res.data['error'])

    def test_cache_invalidation_on_repo_change(self):
        self.client.force_authenticate(user=self.user1)

        # 1. First build creates cache
        g1 = build_dependency_graph(repo_id=self.repo.id, repo_dir=self.repo_dir)
        cache_file = self.repo_dir / '.repomind_impact_cache.json'
        self.assertTrue(cache_file.exists())
        self.assertEqual(len(g1.all_files), 2)

        # 2. Add a new file
        (self.repo_dir / 'extra.py').write_text("from .service import run\n")

        # 3. Next build must detect fingerprint change and include extra.py
        g2 = build_dependency_graph(repo_id=self.repo.id, repo_dir=self.repo_dir)
        self.assertIn('extra.py', g2.all_files)
        # service.py should now have 2 direct dependents: main.py and extra.py
        dependents = [e.dependent_file for e in g2.reverse_graph.get('service.py', [])]
        self.assertIn('extra.py', dependents)
        self.assertIn('main.py', dependents)

    @patch('impact.advisory._get_gemini_client')
    def test_ai_advisory_when_gemini_available(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.text = "Modifying service.py may impact runner workflows in main.py."
        mock_client.models.generate_content.return_value = mock_response
        mock_get_client.return_value = (mock_client, 'gemini-2.5-flash')

        from .advisory import generate_ai_advisory
        data = {
            'target_file': 'service.py',
            'summary': {'direct_dependent_count': 1, 'transitive_dependent_count': 0, 'max_depth': 1},
            'risk_assessment': {'level': 'LOW', 'score': 20, 'reasons': ['1 direct dependent']},
            'direct_dependents': [{'file_path': 'main.py'}],
        }
        res = generate_ai_advisory(data)
        self.assertTrue(res['available'])
        self.assertIn("Modifying service.py", res['insight'])
        self.assertIn("disclaimer", res)

    @patch('impact.advisory._get_gemini_client')
    def test_ai_advisory_graceful_fallback_when_gemini_fails(self, mock_get_client):
        mock_get_client.side_effect = Exception("API rate limited")

        from .advisory import generate_ai_advisory
        data = {'target_file': 'service.py'}
        res = generate_ai_advisory(data)
        self.assertFalse(res['available'])
        self.assertIsNone(res['insight'])
        self.assertIn("disclaimer", res)


class ImpactWorkingTreeCacheInvalidationTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.repo_dir = Path(self.temp_dir)
        self.git_repo = git.Repo.init(self.repo_dir)
        self.git_repo.config_writer().set_value("user", "name", "Test User").release()
        self.git_repo.config_writer().set_value("user", "email", "test@example.com").release()

        # Seed initial files and commit
        (self.repo_dir / 'utils.py').write_text("def compute(): return 1\n")
        (self.repo_dir / 'app.py').write_text("from .utils import compute\ndef main(): return compute()\n")
        self.git_repo.index.add(['utils.py', 'app.py'])
        self.initial_commit = self.git_repo.index.commit("Initial commit")
        self.repo_id = 99

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_cache_reuse_when_repo_unchanged(self):
        # 1. First build creates cache
        g1 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        cache_file = self.repo_dir / CACHE_FILENAME
        self.assertTrue(cache_file.exists())
        rev1 = g1.revision

        # 2. Second build should load from cache without re-parsing files
        with patch('impact.graph.parse_source_file') as mock_parse:
            g2 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
            mock_parse.assert_not_called()
            self.assertEqual(g2.revision, rev1)
            self.assertEqual(g2.all_files, g1.all_files)

    def test_cache_invalidates_after_uncommitted_edit(self):
        # 1. Build initial cache
        g1 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev1 = g1.revision

        # 2. Make an uncommitted edit to utils.py
        (self.repo_dir / 'utils.py').write_text("def compute(): return 42\ndef new_helper(): pass\n")

        # 3. Build graph again; cache must be invalidated and graph updated
        g2 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        self.assertNotEqual(g2.revision, rev1)
        self.assertIn('new_helper', g2.file_metadata['utils.py'].defined_symbols)

    def test_cache_invalidates_after_modifying_already_dirty_file_again(self):
        # 1. Build initial cache
        g1 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev1 = g1.revision

        # 2. First uncommitted edit (marks file dirty)
        (self.repo_dir / 'utils.py').write_text("def compute(): return 'dirty_v1'\n")
        g2 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev2 = g2.revision
        self.assertNotEqual(rev2, rev1)

        # 3. Second uncommitted edit to the same already-dirty file
        (self.repo_dir / 'utils.py').write_text("def compute(): return 'dirty_v2'\n")
        g3 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev3 = g3.revision
        self.assertNotEqual(rev3, rev2)
        self.assertNotEqual(rev3, rev1)

    def test_cache_invalidates_after_adding_untracked_source_file(self):
        # 1. Build initial cache
        g1 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev1 = g1.revision

        # 2. Add a new untracked source file
        (self.repo_dir / 'extra.py').write_text("from .utils import compute\n")
        g2 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev2 = g2.revision

        self.assertNotEqual(rev2, rev1)
        self.assertIn('extra.py', g2.all_files)
        # Verify extra.py is now registered as dependent of utils.py
        dependents = [e.dependent_file for e in g2.reverse_graph.get('utils.py', [])]
        self.assertIn('extra.py', dependents)

    def test_cache_invalidates_after_deleting_source_file(self):
        # 1. Add extra.py and build cache
        (self.repo_dir / 'extra.py').write_text("def helper(): pass\n")
        g1 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev1 = g1.revision
        self.assertIn('extra.py', g1.all_files)

        # 2. Delete extra.py
        (self.repo_dir / 'extra.py').unlink()
        g2 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.repo_dir)
        rev2 = g2.revision

        self.assertNotEqual(rev2, rev1)
        self.assertNotIn('extra.py', g2.all_files)

    def test_cache_file_exclusion_from_fingerprint(self):
        # 1. Calculate revision before cache file exists
        rev_before = get_repository_revision(self.repo_dir)

        # 2. Create the cache file
        cache_file = self.repo_dir / CACHE_FILENAME
        cache_file.write_text('{"revision": "dummy", "repo_id": 99}')

        # 3. Calculate revision after cache file exists
        rev_after = get_repository_revision(self.repo_dir)
        self.assertEqual(rev_before, rev_after)

        # 4. Modify cache file content
        cache_file.write_text('{"different": "content"}')
        rev_after_edit = get_repository_revision(self.repo_dir)
        self.assertEqual(rev_before, rev_after_edit)

        # 5. Non-source files (e.g. README.md, .gitignore) should also not invalidate
        (self.repo_dir / 'README.md').write_text("# Documentation\n")
        rev_after_readme = get_repository_revision(self.repo_dir)
        self.assertEqual(rev_before, rev_after_readme)


class SymbolImpactAnalyzerTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.base_dir = Path(self.temp_dir)
        self.repo_id = 42

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_symbol_impact_precision_python(self):
        """
        Verify that analyzing a specific symbol targets only the active callers of that symbol,
        and cleanly separates passive/unused imports.
        """
        (self.base_dir / 'auth.py').write_text(
            "def func_a(x):\n"
            "    return x + 1\n\n"
            "def func_unused(y):\n"
            "    return y * 2\n"
        )
        (self.base_dir / 'services.py').write_text(
            "from auth import func_a, func_unused\n\n"
            "def helper_b(val):\n"
            "    return func_a(val)\n\n"
            "def helper_c():\n"
            "    return 'hello'\n"
        )

        graph = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.base_dir, force_rebuild=True)

        # 1. Analyze active symbol func_a
        res_a = analyze_symbol_impact(graph, 'auth.py', 'func_a')
        self.assertTrue(res_a['symbol_info']['is_defined'])
        self.assertEqual(res_a['symbol_info']['symbol_type'], 'function')
        self.assertEqual(len(res_a['active_callers']), 1)
        self.assertEqual(res_a['active_callers'][0]['caller_symbol'], 'helper_b')
        self.assertEqual(res_a['active_callers'][0]['file_path'], 'services.py')
        self.assertEqual(len(res_a['passive_imports']), 0)
        self.assertEqual(res_a['summary']['direct_caller_count'], 1)

        # 2. Analyze passive/unused symbol func_unused
        res_unused = analyze_symbol_impact(graph, 'auth.py', 'func_unused')
        self.assertTrue(res_unused['symbol_info']['is_defined'])
        self.assertEqual(len(res_unused['active_callers']), 0)
        self.assertEqual(len(res_unused['passive_imports']), 1)
        self.assertEqual(res_unused['passive_imports'][0]['file_path'], 'services.py')
        self.assertEqual(res_unused['summary']['passive_import_count'], 1)

    def test_symbol_impact_import_alias(self):
        """
        Verify that import aliases (e.g. `from auth import verify_token as vt`)
        are resolved back to the target symbol definition.
        """
        (self.base_dir / 'auth.py').write_text(
            "def verify_token(tok):\n"
            "    return True\n"
        )
        (self.base_dir / 'client.py').write_text(
            "from auth import verify_token as vt\n\n"
            "def do_login(token):\n"
            "    return vt(token)\n"
        )

        graph = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.base_dir, force_rebuild=True)
        res = analyze_symbol_impact(graph, 'auth.py', 'verify_token')

        self.assertEqual(len(res['active_callers']), 1)
        caller = res['active_callers'][0]
        self.assertEqual(caller['caller_symbol'], 'do_login')
        self.assertEqual(caller['file_path'], 'client.py')
        self.assertEqual(caller['depth'], 1)
        self.assertIn("auth.py::verify_token -> client.py::do_login", res['call_chains'])

    def test_symbol_impact_transitive_chain(self):
        """
        Verify multi-tier transitive symbol call propagation:
        tier1.py::base_op <- tier2.py::mid_op <- tier3.py::top_op
        """
        (self.base_dir / 'tier1.py').write_text(
            "def base_op(x):\n"
            "    return x * 10\n"
        )
        (self.base_dir / 'tier2.py').write_text(
            "from tier1 import base_op\n\n"
            "def mid_op(x):\n"
            "    return base_op(x) + 5\n"
        )
        (self.base_dir / 'tier3.py').write_text(
            "from tier2 import mid_op\n\n"
            "def top_op(x):\n"
            "    return mid_op(x) / 2\n"
        )

        graph = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.base_dir, force_rebuild=True)
        res = analyze_symbol_impact(graph, 'tier1.py', 'base_op')

        self.assertEqual(res['summary']['direct_caller_count'], 1)
        self.assertEqual(res['summary']['transitive_caller_count'], 1)
        self.assertEqual(res['summary']['total_active_callers'], 2)
        self.assertEqual(res['summary']['max_call_depth'], 2)

        direct_caller = res['direct_callers'][0]
        self.assertEqual(direct_caller['file_path'], 'tier2.py')
        self.assertEqual(direct_caller['caller_symbol'], 'mid_op')
        self.assertEqual(direct_caller['depth'], 1)

        trans_caller = res['transitive_callers'][0]
        self.assertEqual(trans_caller['file_path'], 'tier3.py')
        self.assertEqual(trans_caller['caller_symbol'], 'top_op')
        self.assertEqual(trans_caller['depth'], 2)

        expected_chain = "tier1.py::base_op -> tier2.py::mid_op -> tier3.py::top_op"
        self.assertIn(expected_chain, res['call_chains'])

    def test_symbol_impact_js_ts(self):
        """
        Verify JS/TS symbol call extraction, class method enclosing scopes, and named import aliases.
        """
        (self.base_dir / 'math.js').write_text(
            "export function add(a, b) {\n"
            "    return a + b;\n"
            "}\n"
            "export function multiply(a, b) {\n"
            "    return a * b;\n"
            "}\n"
        )
        (self.base_dir / 'calc.js').write_text(
            "import { add as sum, multiply } from './math';\n\n"
            "export class Calculator {\n"
            "    compute(x, y) {\n"
            "        return sum(x, y);\n"
            "    }\n"
            "}\n"
        )

        graph = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.base_dir, force_rebuild=True)

        # 1. Analyze add
        res_add = analyze_symbol_impact(graph, 'math.js', 'add')
        self.assertEqual(len(res_add['active_callers']), 1)
        caller = res_add['active_callers'][0]
        self.assertEqual(caller['file_path'], 'calc.js')
        self.assertIn('compute', caller['caller_symbol'])
        self.assertEqual(len(res_add['passive_imports']), 0)

        # 2. Analyze multiply
        res_mul = analyze_symbol_impact(graph, 'math.js', 'multiply')
        self.assertEqual(len(res_mul['active_callers']), 0)
        self.assertEqual(len(res_mul['passive_imports']), 1)
        self.assertEqual(res_mul['passive_imports'][0]['file_path'], 'calc.js')

    def test_symbol_impact_cache_roundtrip(self):
        """
        Verify that graph cache stores CACHE_SCHEMA_VERSION = 2 with symbol_usage and symbol_defs,
        and that a cache with an obsolete schema_version triggers automatic rebuild.
        """
        import json
        (self.base_dir / 'a.py').write_text("def fn(): pass\n")
        (self.base_dir / 'b.py').write_text("from .a import fn\ndef call_fn(): fn()\n")

        # 1. Build graph & verify cache file
        graph1 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.base_dir, force_rebuild=True)
        cache_file = self.base_dir / CACHE_FILENAME
        self.assertTrue(cache_file.exists())

        with open(cache_file, 'r', encoding='utf-8') as f:
            data = json.load(f)

        self.assertEqual(data.get('schema_version'), CACHE_SCHEMA_VERSION)
        self.assertIn('symbol_defs', data['file_metadata']['a.py'])
        rev_edges = data['reverse_graph']['a.py']
        self.assertTrue(len(rev_edges) > 0)
        self.assertIn('symbol_usage', rev_edges[0])
        self.assertIn('fn', rev_edges[0]['symbol_usage'])

        # 2. Load from cache
        graph2 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.base_dir)
        self.assertEqual(graph2.revision, graph1.revision)
        self.assertIn('symbol_usage', asdict(graph2.reverse_graph['a.py'][0]))

        # 3. Simulate obsolete cache schema version
        data['schema_version'] = 1
        with open(cache_file, 'w', encoding='utf-8') as f:
            json.dump(data, f)

        # Graph should automatically invalidate and rebuild with schema version 2
        graph3 = build_dependency_graph(repo_id=self.repo_id, repo_dir=self.base_dir)
        with open(cache_file, 'r', encoding='utf-8') as f:
            updated_data = json.load(f)
        self.assertEqual(updated_data.get('schema_version'), CACHE_SCHEMA_VERSION)

    def test_symbol_impact_api_endpoint(self):
        """
        Verify API endpoint handling of symbol_name vs legacy single-file analysis.
        """
        from django.conf import settings
        user = User.objects.create_user(username='sym_user', password='password123')
        repo = Repository.objects.create(
            user=user,
            url='https://github.com/sym_user/sym-repo',
            owner='sym_user',
            name='sym-repo',
            status=Repository.Status.SUCCESS,
        )
        api_repo_dir = settings.CLONED_REPOS_DIR / f"{repo.owner}_{repo.name}_{repo.id}"
        api_repo_dir.mkdir(parents=True, exist_ok=True)
        try:
            (api_repo_dir / 'auth.py').write_text("def verify(): pass\n")
            (api_repo_dir / 'views.py').write_text("from .auth import verify\ndef endpoint(): verify()\n")

            client = APIClient()
            client.force_authenticate(user=user)

            # 1. Symbol analysis request
            res_sym = client.post(
                f'/api/repositories/{repo.id}/impact/',
                {'file_path': 'auth.py', 'symbol_name': 'verify'},
                format='json',
            )
            self.assertEqual(res_sym.status_code, status.HTTP_200_OK)
            self.assertIn('target_symbol', res_sym.data)
            self.assertEqual(res_sym.data['target_symbol'], 'verify')
            self.assertIn('symbol_info', res_sym.data)
            self.assertIn('active_callers', res_sym.data)
            self.assertIn('ai_advisory', res_sym.data)
            self.assertEqual(len(res_sym.data['active_callers']), 1)
            self.assertEqual(res_sym.data['active_callers'][0]['caller_symbol'], 'endpoint')

            # 2. Legacy single-file request without symbol_name returns legacy schema
            res_legacy = client.post(
                f'/api/repositories/{repo.id}/impact/',
                {'file_path': 'auth.py'},
                format='json',
            )
            self.assertEqual(res_legacy.status_code, status.HTTP_200_OK)
            self.assertNotIn('target_symbol', res_legacy.data)
            self.assertIn('direct_dependents', res_legacy.data)
            self.assertIn('transitive_dependents', res_legacy.data)
            self.assertIn('dependency_tree', res_legacy.data)
        finally:
            if api_repo_dir.exists():
                shutil.rmtree(api_repo_dir, ignore_errors=True)


class ImpactAgentToolsTests(TestCase):
    def setUp(self):
        from django.conf import settings
        self.user1 = User.objects.create_user(username='tool_user1', password='password123')
        self.user2 = User.objects.create_user(username='tool_user2', password='password123')

        self.repo1 = Repository.objects.create(
            user=self.user1,
            url='https://github.com/tool_user1/repo1',
            owner='tool_user1',
            name='repo1',
            status=Repository.Status.SUCCESS,
        )

        self.repo1_dir = settings.CLONED_REPOS_DIR / f"{self.repo1.owner}_{self.repo1.name}_{self.repo1.id}"
        self.repo1_dir.mkdir(parents=True, exist_ok=True)

        (self.repo1_dir / 'models.py').write_text("class User:\n    pass\n\ndef helper():\n    pass\n")
        (self.repo1_dir / 'views.py').write_text(
            "from .models import User, helper\n\n"
            "def get_user():\n"
            "    helper()\n"
            "    return User()\n"
        )
        (self.repo1_dir / 'urls.py').write_text(
            "from .views import get_user\n\n"
            "def route():\n"
            "    return get_user()\n"
        )

    def tearDown(self):
        if self.repo1_dir.exists():
            shutil.rmtree(self.repo1_dir, ignore_errors=True)

    def test_tool_user_isolation(self):
        """
        Calling any tool with repository_id owned by user1 while authenticated as user2
        must raise Repository.DoesNotExist, preventing unauthorized IDOR access.
        """
        # User 2 attempts to call list_impact_files on User 1's repo
        with self.assertRaises(Repository.DoesNotExist):
            list_impact_files(self.user2, self.repo1.id)

        # User 2 attempts to call analyze_file_impact_tool on User 1's repo
        with self.assertRaises(Repository.DoesNotExist):
            analyze_file_impact_tool(self.user2, self.repo1.id, 'models.py')

        # User 2 attempts to call analyze_multi_file_impact_tool on User 1's repo
        with self.assertRaises(Repository.DoesNotExist):
            analyze_multi_file_impact_tool(self.user2, self.repo1.id, ['models.py'])

        # User 2 attempts to call analyze_symbol_impact_tool on User 1's repo
        with self.assertRaises(Repository.DoesNotExist):
            analyze_symbol_impact_tool(self.user2, self.repo1.id, 'models.py', 'User')

        # User 2 attempts to use execute_impact_tool dispatcher on User 1's repo
        with self.assertRaises(Repository.DoesNotExist):
            execute_impact_tool(self.user2, self.repo1.id, 'list_impact_files', {})

    def test_tool_path_traversal_blocked(self):
        """
        Passing path traversal strings must be caught by validate_safe_path and rejected.
        """
        with self.assertRaises(SecurityException):
            analyze_file_impact_tool(self.user1, self.repo1.id, '../outside.py')

        with self.assertRaises(SecurityException):
            analyze_multi_file_impact_tool(self.user1, self.repo1.id, ['models.py', '../../outside.py'])

        with self.assertRaises(SecurityException):
            analyze_symbol_impact_tool(self.user1, self.repo1.id, '../outside.py', 'User')

    def test_tools_end_to_end_and_json_serializable(self):
        """
        Verify all 4 core tool functions execute successfully and return clean,
        JSON-serializable dictionaries.
        """
        import json

        # 1. list_impact_files
        list_res = list_impact_files(self.user1, self.repo1.id)
        self.assertEqual(list_res['repository_id'], self.repo1.id)
        self.assertIn('models.py', list_res['files'])
        self.assertIn('views.py', list_res['files'])
        self.assertIn('urls.py', list_res['files'])
        json_list = json.dumps(list_res)
        self.assertTrue(len(json_list) > 0)

        # 2. analyze_file_impact_tool
        file_res = analyze_file_impact_tool(self.user1, self.repo1.id, 'models.py')
        self.assertIn('direct_dependents', file_res)
        self.assertIn('transitive_dependents', file_res)
        self.assertEqual(len(file_res['direct_dependents']), 1)
        self.assertEqual(file_res['direct_dependents'][0]['file_path'], 'views.py')
        json_file = json.dumps(file_res)
        self.assertTrue(len(json_file) > 0)

        # 3. analyze_multi_file_impact_tool
        multi_res = analyze_multi_file_impact_tool(self.user1, self.repo1.id, ['models.py', 'views.py'])
        self.assertEqual(multi_res['summary']['target_file_count'], 2)
        self.assertIn('convergence_hubs', multi_res)
        json_multi = json.dumps(multi_res)
        self.assertTrue(len(json_multi) > 0)

        # 4. analyze_symbol_impact_tool
        sym_res = analyze_symbol_impact_tool(self.user1, self.repo1.id, 'models.py', 'helper')
        self.assertTrue(sym_res['symbol_info']['is_defined'])
        self.assertEqual(len(sym_res['direct_callers']), 1)
        self.assertEqual(sym_res['direct_callers'][0]['caller_symbol'], 'get_user')
        self.assertEqual(len(sym_res['transitive_callers']), 1)
        self.assertEqual(sym_res['transitive_callers'][0]['caller_symbol'], 'route')
        self.assertEqual(len(sym_res['active_callers']), 2)
        json_sym = json.dumps(sym_res)
        self.assertTrue(len(json_sym) > 0)

    def test_execute_impact_tool_dispatcher(self):
        """
        Verify execute_impact_tool dispatches all 4 tool schemas, ignores spoofed tenant parameters,
        and rejects unknown tool names.
        """
        # 1. Dispatch list_impact_files
        res1 = execute_impact_tool(self.user1, self.repo1.id, 'list_impact_files', {})
        self.assertIn('files', res1)

        # 2. Dispatch analyze_file_impact with spoofed arguments
        spoofed_args = {
            'repository_id': 99999,
            'user': 'spoofed_admin',
            'file_path': 'models.py',
            'max_depth': 4,
        }
        res2 = execute_impact_tool(self.user1, self.repo1.id, 'analyze_file_impact', spoofed_args)
        self.assertEqual(res2['target_file'], 'models.py')
        self.assertEqual(res2['repository_id'], self.repo1.id)

        # 3. Dispatch analyze_multi_file_impact
        res3 = execute_impact_tool(
            self.user1,
            self.repo1.id,
            'analyze_multi_file_impact',
            {'file_paths': ['models.py', 'urls.py']},
        )
        self.assertEqual(res3['summary']['target_file_count'], 2)

        # 4. Dispatch analyze_symbol_impact
        res4 = execute_impact_tool(
            self.user1,
            self.repo1.id,
            'analyze_symbol_impact',
            {'file_path': 'models.py', 'symbol_name': 'helper'},
        )
        self.assertEqual(res4['target_symbol'], 'helper')

        # 5. Unknown tool rejected
        with self.assertRaises(ValueError) as ctx:
            execute_impact_tool(self.user1, self.repo1.id, 'non_existent_tool', {})
        self.assertIn('Unknown tool', str(ctx.exception))

    def test_tool_max_depth_clamping(self):
        """
        Verify that extreme max_depth parameters are clamped safely to [1, 10].
        """
        # Huge depth (e.g. 999) clamped to 10
        res_high = analyze_file_impact_tool(self.user1, self.repo1.id, 'models.py', max_depth=999)
        self.assertIn('direct_dependents', res_high)

        # Negative depth clamped to 1
        res_low = analyze_file_impact_tool(self.user1, self.repo1.id, 'models.py', max_depth=-5)
        self.assertIn('direct_dependents', res_low)
        # With max_depth=1, urls.py (at depth 2) should not be reached
        self.assertEqual(len(res_low['transitive_dependents']), 0)


