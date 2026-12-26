"""
Unit tests for pgvector `embedding_vec` + HNSW index migrations and
`knowledge_service._apply_pgvector_column`.
"""

import importlib
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

embeddings_hnsw_migration = importlib.import_module(
    "embeddings.migrations.0003_pgvector_embedding_vec_hnsw"
)
memory_hnsw_migration = importlib.import_module(
    "memory.migrations.0002_pgvector_commitmemory_hnsw"
)


def _make_mock_schema_editor(vendor: str):
    editor = MagicMock()
    editor.connection.vendor = vendor
    cursor = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = cursor
    cm.__exit__.return_value = False
    editor.connection.cursor.return_value = cm
    return editor, cursor


class PgvectorHnswMigrationTests(SimpleTestCase):
    def test_codechunk_migration_noop_on_sqlite(self):
        editor, cursor = _make_mock_schema_editor("sqlite")
        embeddings_hnsw_migration.apply_pgvector_hnsw(None, editor)
        editor.connection.cursor.assert_not_called()
        cursor.execute.assert_not_called()

    def test_codechunk_reverse_noop_on_sqlite(self):
        editor, cursor = _make_mock_schema_editor("sqlite")
        embeddings_hnsw_migration.reverse_pgvector_hnsw(None, editor)
        editor.connection.cursor.assert_not_called()
        cursor.execute.assert_not_called()

    def test_codechunk_migration_executes_pgvector_and_hnsw_sql_on_postgres(self):
        editor, cursor = _make_mock_schema_editor("postgresql")
        embeddings_hnsw_migration.apply_pgvector_hnsw(None, editor)

        sql_calls = [call.args[0] for call in cursor.execute.call_args_list]
        joined = "\n".join(sql_calls)

        self.assertEqual(len(sql_calls), 4)
        self.assertIn("CREATE EXTENSION IF NOT EXISTS vector", joined)
        self.assertIn(
            "ALTER TABLE embeddings_codechunk ADD COLUMN IF NOT EXISTS embedding_vec vector(384)",
            joined,
        )
        self.assertIn("UPDATE embeddings_codechunk", joined)
        self.assertIn("embedding IS NOT NULL", joined)
        self.assertIn("embedding_vec IS NULL", joined)
        self.assertIn("jsonb_array_length(embedding::jsonb) = 384", joined)
        self.assertIn("idx_codechunk_embedding_vec_hnsw", joined)
        self.assertIn("USING hnsw (embedding_vec vector_cosine_ops)", joined)
        self.assertIn("WITH (m = 16, ef_construction = 64)", joined)

    def test_codechunk_reverse_drops_hnsw_index_on_postgres(self):
        editor, cursor = _make_mock_schema_editor("postgresql")
        embeddings_hnsw_migration.reverse_pgvector_hnsw(None, editor)

        self.assertEqual(cursor.execute.call_count, 1)
        sql = cursor.execute.call_args[0][0]
        self.assertEqual(sql, "DROP INDEX IF EXISTS idx_codechunk_embedding_vec_hnsw;")

    def test_commitmemory_migration_noop_on_sqlite(self):
        editor, cursor = _make_mock_schema_editor("sqlite")
        memory_hnsw_migration.apply_pgvector_commitmemory_hnsw(None, editor)
        editor.connection.cursor.assert_not_called()
        cursor.execute.assert_not_called()

    def test_commitmemory_reverse_noop_on_sqlite(self):
        editor, cursor = _make_mock_schema_editor("sqlite")
        memory_hnsw_migration.reverse_pgvector_commitmemory_hnsw(None, editor)
        editor.connection.cursor.assert_not_called()
        cursor.execute.assert_not_called()

    def test_commitmemory_migration_executes_pgvector_and_hnsw_sql_on_postgres(self):
        editor, cursor = _make_mock_schema_editor("postgresql")
        memory_hnsw_migration.apply_pgvector_commitmemory_hnsw(None, editor)

        sql_calls = [call.args[0] for call in cursor.execute.call_args_list]
        joined = "\n".join(sql_calls)

        self.assertEqual(len(sql_calls), 3)
        self.assertIn("CREATE EXTENSION IF NOT EXISTS vector", joined)
        self.assertIn(
            "ALTER TABLE memory_commitmemory ADD COLUMN IF NOT EXISTS embedding_vec vector(384)",
            joined,
        )
        self.assertIn("idx_commitmemory_embedding_vec_hnsw", joined)
        self.assertIn("USING hnsw (embedding_vec vector_cosine_ops)", joined)
        self.assertIn("WITH (m = 16, ef_construction = 64)", joined)

    def test_commitmemory_reverse_drops_hnsw_index_on_postgres(self):
        editor, cursor = _make_mock_schema_editor("postgresql")
        memory_hnsw_migration.reverse_pgvector_commitmemory_hnsw(None, editor)

        self.assertEqual(cursor.execute.call_count, 1)
        sql = cursor.execute.call_args[0][0]
        self.assertEqual(sql, "DROP INDEX IF EXISTS idx_commitmemory_embedding_vec_hnsw;")

    @patch("embeddings.knowledge_service._pgvector_available", return_value=True)
    @patch("embeddings.knowledge_service.connection")
    def test_apply_pgvector_column_backfills_valid_vectors(self, mock_conn, _mock_avail):
        cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = cursor
        mock_conn.cursor.return_value.__exit__.return_value = False

        repo = MagicMock()
        repo.id = 42

        from embeddings.knowledge_service import _apply_pgvector_column

        _apply_pgvector_column(repo)
        self.assertEqual(cursor.execute.call_count, 1)
        sql, params = cursor.execute.call_args[0]
        self.assertIn("UPDATE embeddings_codechunk", sql)
        self.assertIn("embedding IS NOT NULL", sql)
        self.assertIn("embedding_vec IS NULL", sql)
        self.assertIn("jsonb_array_length(embedding::jsonb) = 384", sql)
        self.assertEqual(params, [42])
