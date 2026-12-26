"""
PostgreSQL-only migration ensuring `memory_commitmemory.embedding_vec vector(384)`
exists and adding an HNSW cosine-distance index for approximate nearest-neighbor
commit memory search.

No-op on non-PostgreSQL backends (e.g., SQLite local dev/test).
"""

from django.db import migrations


def apply_pgvector_commitmemory_hnsw(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        cursor.execute(
            "ALTER TABLE memory_commitmemory "
            "ADD COLUMN IF NOT EXISTS embedding_vec vector(384);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_commitmemory_embedding_vec_hnsw "
            "ON memory_commitmemory "
            "USING hnsw (embedding_vec vector_cosine_ops) "
            "WITH (m = 16, ef_construction = 64);"
        )


def reverse_pgvector_commitmemory_hnsw(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP INDEX IF EXISTS idx_commitmemory_embedding_vec_hnsw;")


class Migration(migrations.Migration):

    dependencies = [
        ("memory", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(
            apply_pgvector_commitmemory_hnsw,
            reverse_pgvector_commitmemory_hnsw,
        ),
    ]
