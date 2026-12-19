"""a4"""
from typing import Sequence

revision: str = 'a4'
down_revision: str | Sequence[str] | None = ('a2', 'a3')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade():
    pass


def downgrade():
    pass
