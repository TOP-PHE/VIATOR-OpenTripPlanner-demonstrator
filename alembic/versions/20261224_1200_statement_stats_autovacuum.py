"""What every statement costs, and VACUUM sooner on the tables coverage runs fill.

- `pg_stat_statements`: the extension whose view lists, per statement, how often it ran and what
  it cost. The server loads its library (`shared_preload_libraries`, docker/docker-compose.yml);
  this creates the view in VIATOR's database. Creating it takes a superuser, which the role of
  docker/.env is (the postgres image makes POSTGRES_USER one); under another role nothing is
  created and a notice says so.
- Autovacuum: by default a table is vacuumed once a fifth of its rows are dead, and analysed once
  a tenth have changed. The four tables a coverage run or a search writes by the hundred thousand
  (`journey_searches`, `journey_search_executions`, `journey_trips`, `network_coverage_results`)
  are vacuumed at 2 % and analysed at 1 %, so that the purge's dead rows go and the planner's
  counts follow.

Nothing is copied. Re-runnable. The downgrade resets the four tables to the server's defaults and
leaves the extension, as other extensions are left.

Revision ID: 20261224_1200_statement_stats_autovacuum
Revises: 20261116_1200_hafas_places
Create Date: 2026-12-24 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261224_1200_statement_stats_autovacuum"
down_revision: str | Sequence[str] | None = "20261116_1200_hafas_places"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHURN_TABLES = (
    "journey_searches",
    "journey_search_executions",
    "journey_trips",
    "network_coverage_results",
)
VACUUM_SCALE_FACTOR = 0.02
ANALYZE_SCALE_FACTOR = 0.01

_CREATE_STATEMENT_STATS = """
DO $$
BEGIN
    IF (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
        CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
    ELSE
        RAISE NOTICE 'pg_stat_statements not created: the role % is not a superuser', current_user;
    END IF;
END
$$;
"""


def upgrade() -> None:
    op.execute(_CREATE_STATEMENT_STATS)
    for table in CHURN_TABLES:
        op.execute(
            f"ALTER TABLE {table} SET ("
            f"autovacuum_vacuum_scale_factor = {VACUUM_SCALE_FACTOR}, "
            f"autovacuum_analyze_scale_factor = {ANALYZE_SCALE_FACTOR})"
        )


def downgrade() -> None:
    for table in CHURN_TABLES:
        op.execute(
            f"ALTER TABLE {table} RESET "
            "(autovacuum_vacuum_scale_factor, autovacuum_analyze_scale_factor)"
        )
