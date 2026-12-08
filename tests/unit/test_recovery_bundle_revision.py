"""RecoveryBundleService._alembic_revision with and without an alembic_version table (issue 0195)."""

from sqlalchemy import text

from issue_tracker.services.recovery_bundle import RecoveryBundleService


def test_alembic_revision_is_none_without_version_table(session):
    # The test schema comes from create_all, so there is no alembic_version table.
    assert RecoveryBundleService(session)._alembic_revision() is None
    # The check must not leave the session unusable (a failed SELECT aborts a PostgreSQL transaction).
    assert session.execute(text("select 1")).scalar_one() == 1


def test_alembic_revision_reads_current_version(session):
    session.execute(text("create table alembic_version (version_num varchar(32) not null)"))
    session.execute(text("insert into alembic_version (version_num) values ('0004_cancelled_issue_status')"))
    try:
        assert RecoveryBundleService(session)._alembic_revision() == "0004_cancelled_issue_status"
    finally:
        session.execute(text("drop table alembic_version"))
        session.commit()
