"""Persist per-task Telemetry identity on the spot row.

Finished managed jobs tear down the live cluster handle, so the dashboard
used to lose ``var-cluster`` and GPU-panel hints. Storing
``cluster_name_on_cloud`` (Text) and ``accelerators`` (JSON) on the spot
row (keyed by managed job id + task id) keeps each finished task's
Grafana filter and ``hasAccelerator`` correct after teardown.

Revision ID: 036
Revises: 032
Create Date: 2026-12-09

"""
# pylint: disable=invalid-name
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from sky.utils.db import db_utils

# revision identifiers, used by Alembic.
revision: str = '036'
down_revision: Union[str, Sequence[str], None] = '032'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade():
    """Add spot.cluster_name_on_cloud and spot.accelerators."""
    with op.get_context().autocommit_block():
        db_utils.add_column_to_table_alembic('spot',
                                             'cluster_name_on_cloud',
                                             sa.Text(),
                                             server_default=None)
        db_utils.add_column_to_table_alembic('spot',
                                             'accelerators',
                                             sa.JSON(),
                                             server_default=None)


def downgrade():
    """No downgrade logic."""
    pass
