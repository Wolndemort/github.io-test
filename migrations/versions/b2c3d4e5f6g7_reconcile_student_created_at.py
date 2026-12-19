"""Ensure the student registration timestamp exists on upgraded databases."""

from alembic import op


revision = "b2c3d4e5f6g7"
down_revision = "a2b3c4d5e6f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE students ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT now()")
    op.execute("CREATE INDEX IF NOT EXISTS ix_students_created_at ON students (created_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_students_created_at")
    op.execute("ALTER TABLE students DROP COLUMN IF EXISTS created_at")
