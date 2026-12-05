"""add_password_reset_otp

Revision ID: 013
Revises: 012
Create Date: 2026-11-28

Creates the dedicated ``password_reset_otp`` table for storing hashed 6-digit
OTP verification codes with 5-minute expiry, attempt counting, cooldown
tracking, and one-time invalidation.
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '013'
down_revision: Union[str, Sequence[str], None] = '012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'password_reset_otp',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('user_id', sa.String(), nullable=False),
        sa.Column('email', sa.String(), nullable=False),
        sa.Column('otp_hash', sa.String(), nullable=False),
        sa.Column('reset_token_hash', sa.String(), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('max_attempts', sa.Integer(), nullable=False, server_default='5'),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('cooldown_until', sa.DateTime(), nullable=False),
        sa.Column('verified_at', sa.DateTime(), nullable=True),
        sa.Column('used_at', sa.DateTime(), nullable=True),
        sa.Column('invalidated_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_password_reset_otp_user_id', 'password_reset_otp', ['user_id'])
    op.create_index('ix_password_reset_otp_email', 'password_reset_otp', ['email'])
    op.create_index('ix_password_reset_otp_email_created', 'password_reset_otp', ['email', 'created_at'])
    op.create_index('ix_password_reset_otp_user_created', 'password_reset_otp', ['user_id', 'created_at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_password_reset_otp_user_created', table_name='password_reset_otp')
    op.drop_index('ix_password_reset_otp_email_created', table_name='password_reset_otp')
    op.drop_index('ix_password_reset_otp_email', table_name='password_reset_otp')
    op.drop_index('ix_password_reset_otp_user_id', table_name='password_reset_otp')
    op.drop_table('password_reset_otp')
