"""
PostgreSQL-only migration adding the pgvector `embedding_vec vector(384)` column
to `embeddings_codechunk`, safely backfilling existing JSON embeddings, and
creating an HNSW cosine-distance index for approximate nearest-neighbor search.

No-op on non-PostgreSQL backends (e.g., SQLite local dev/test).
"""

from django.db import migrations


def apply_pgvector_hnsw(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        cursor.execute(
            "ALTER TABLE embeddings_codechunk "
            "ADD COLUMN IF NOT EXISTS embedding_vec vector(384);"
        )
        cursor.execute(
            """
            UPDATE embeddings_codechunk
            SET embedding_vec = embedding::text::vector
            WHERE embedding IS NOT NULL
              AND embedding_vec IS NULL
              AND jsonb_typeof(embedding::jsonb) = 'array'
              AND jsonb_array_length(embedding::jsonb) = 384
              AND NOT EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements(embedding::jsonb) AS elem
                  WHERE jsonb_typeof(elem) <> 'number'
              );
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_codechunk_embedding_vec_hnsw "
            "ON embeddings_codechunk "
            "USING hnsw (embedding_vec vector_cosine_ops) "
            "WITH (m = 16, ef_construction = 64);"
        )


def reverse_pgvector_hnsw(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP INDEX IF EXISTS idx_codechunk_embedding_vec_hnsw;")


class Migration(migrations.Migration):

    dependencies = [
        ("embeddings", "0002_phase21_codechunk_enrichment"),
    ]

    operations = [
        migrations.RunPython(apply_pgvector_hnsw, reverse_pgvector_hnsw),
    ]
