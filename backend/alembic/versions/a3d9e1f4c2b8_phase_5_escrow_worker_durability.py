"""phase_5_escrow_worker_durability

Revision ID: a3d9e1f4c2b8
Revises: f7b9c2d4e8a1
Create Date: 2026-11-28 21:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a3d9e1f4c2b8'
down_revision: Union[str, Sequence[str], None] = 'f7b9c2d4e8a1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add durable worker lease and retry backoff columns to payments."""
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if 'payments' in inspector.get_table_names():
        cols = {c['name'] for c in inspector.get_columns('payments')}
        with op.batch_alter_table('payments') as batch_op:
            if 'processing_owner' not in cols:
                batch_op.add_column(sa.Column('processing_owner', sa.String(), nullable=True))
            if 'processing_started_at' not in cols:
                batch_op.add_column(sa.Column('processing_started_at', sa.DateTime(timezone=True), nullable=True))
            if 'next_retry_at' not in cols:
                batch_op.add_column(sa.Column('next_retry_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Remove escrow worker durability columns."""
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if 'payments' in inspector.get_table_names():
        cols = {c['name'] for c in inspector.get_columns('payments')}
        with op.batch_alter_table('payments') as batch_op:
            if 'next_retry_at' in cols:
                batch_op.drop_column('next_retry_at')
            if 'processing_started_at' in cols:
                batch_op.drop_column('processing_started_at')
            if 'processing_owner' in cols:
                batch_op.drop_column('processing_owner')
