"""a2"""
from typing import Sequence

revision: str = 'a2'
down_revision: str | Sequence[str] | None = 'a1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade():
    pass


def downgrade():
    pass
