import arrow
from sqlalchemy import text

from app.db import Session
from app.log import LOG


def cleanup_old_email_logs(oldest_allowed: arrow.Arrow, batch_size: int = 500):
    cutoff = oldest_allowed.isoformat()
    first_id = Session.execute(text("SELECT min(id) FROM email_log")).scalar()
    # Ordered by created_at so Postgres walks ix_email_log_created_at backwards and
    # stops at the first match, instead of scanning every newer row.
    last_id = Session.execute(
        text(
            "SELECT id FROM email_log WHERE created_at < :cutoff "
            "ORDER BY created_at DESC LIMIT 1"
        ),
        {"cutoff": cutoff},
    ).scalar()
    if last_id is None:
        LOG.i(f"No EmailLog older than {oldest_allowed}")
        return

    LOG.i(f"Deleting EmailLog older than {oldest_allowed}, ids {first_id}-{last_id}")
    total = 0
    for start in range(first_id - 1, last_id, batch_size):
        end = min(start + batch_size, last_id)
        # SET LOCAL ends with the commit, so the timeout doesn't leak.
        Session.execute(text("SET LOCAL statement_timeout = 30000"))
        # created_at is checked again because ids are not strictly in created_at order.
        total += Session.execute(
            text(
                "DELETE FROM email_log "
                "WHERE id > :start AND id <= :end AND created_at < :cutoff"
            ),
            {"start": start, "end": end, "cutoff": cutoff},
        ).rowcount
        Session.commit()
    LOG.i(f"Deleted {total} EmailLog entries")
