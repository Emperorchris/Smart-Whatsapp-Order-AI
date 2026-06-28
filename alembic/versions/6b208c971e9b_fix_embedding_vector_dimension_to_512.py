"""fix_embedding_vector_dimension_to_512

Revision ID: 6b208c971e9b
Revises: bd619d1ea535
Create Date: 2026-06-28 17:17:17.649641

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6b208c971e9b'
down_revision: Union[str, Sequence[str], None] = 'bd619d1ea535'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE product_embeddings ALTER COLUMN embedding TYPE vector(512)")


def downgrade() -> None:
    op.execute("ALTER TABLE product_embeddings ALTER COLUMN embedding TYPE vector(800)")
