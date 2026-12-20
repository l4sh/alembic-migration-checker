"""a4"""
from typing import Sequence, Union

revision: str = 'a4'
down_revision: Union[str, Sequence[str], None] = ('a2', 'a3')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade():
    pass


def downgrade():
    pass
