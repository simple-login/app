"""Each revision since 2441b7ff5da9 upgrades, downgrades one step and upgrades again."""

import os

import pytest
from alembic.config import Config
from alembic_gauntlet import (
    get_all_revisions,
    get_current_revision,
    run_alembic_downgrade,
    run_alembic_upgrade,
)
from alembic_gauntlet.testing import MigrationSchemaMixin
from sqlalchemy.engine import make_url

from app import config

# Older downgrades were never kept working (many drop constraints autogenerate left unnamed),
# so the stairway starts here. Moving it back is a matter of fixing those revisions first.
STAIRWAY_FROM = "2441b7ff5da9"


@pytest.fixture(scope="session")
def migration_db_url() -> str:
    # alembic-gauntlet needs an async driver; psycopg 3 is already a dependency.
    url = make_url(config.DB_URI)
    return url.set(drivername="postgresql+psycopg").render_as_string(
        hide_password=False
    )


class TestMigrations(MigrationSchemaMixin):
    @pytest.fixture
    def alembic_config(self) -> Config:
        return Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))

    async def test_stairway(
        self, alembic_config, migration_engine, isolated_migration_schema
    ):
        revisions = get_all_revisions(alembic_config)
        start = revisions.index(STAIRWAY_FROM)
        run = {
            "target_schema": isolated_migration_schema,
            # Several revisions build indexes CONCURRENTLY inside autocommit_block().
            "transaction_mode": "alembic",
            # pg_trgm is installed in public once CI has run `alembic upgrade head` there.
            "search_path_extra": ("public",),
        }

        await run_alembic_upgrade(
            migration_engine, alembic_config, revision=revisions[start - 1], **run
        )
        for previous, revision in zip(revisions[start - 1 :], revisions[start:]):
            await run_alembic_upgrade(
                migration_engine, alembic_config, revision=revision, **run
            )
            await run_alembic_downgrade(
                migration_engine, alembic_config, revision=previous, **run
            )
            current = await get_current_revision(
                migration_engine, target_schema=isolated_migration_schema
            )
            assert (
                current == previous
            ), f"downgrade of {revision} left the database at {current}"
            await run_alembic_upgrade(
                migration_engine, alembic_config, revision=revision, **run
            )
