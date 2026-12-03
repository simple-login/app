import time
from typing import Optional

import arrow
from sqlalchemy import text

from app.db import Session
from app.log import LOG

EMAIL_LOG_RETENTION_DAYS = 14
DEFAULT_BATCH_SIZE = 5000
DEFAULT_SLEEP_BETWEEN_BATCHES = 0.1
STATEMENT_TIMEOUT_MS = 30000

# Walks backwards on ix_email_log_created_at and stops at the first row, so it
# is cheap. max(id) WHERE created_at < x could pick a backward pkey scan that
# filters through every row newer than the cutoff.
_LAST_ID_BEFORE_CUTOFF = text(
    "SELECT id FROM email_log WHERE created_at < :cutoff_time "
    "ORDER BY created_at DESC LIMIT 1"
)
_FIRST_ID = text("SELECT min(id) FROM email_log")
_DELETE_RANGE = text(
    "DELETE FROM email_log "
    "WHERE id > :start_id AND id <= :end_id AND created_at < :cutoff_time"
)


def cleanup_old_email_logs(
    oldest_allowed: Optional[arrow.Arrow] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    sleep_between_batches: float = DEFAULT_SLEEP_BETWEEN_BATCHES,
) -> int:
    """Delete EmailLog rows created before oldest_allowed.

    Deletes walk forward over primary key ranges, so a batch never re-reads the
    index entries that earlier batches left dead (the old
    `ORDER BY created_at LIMIT n` subquery restarted from the oldest end of
    ix_email_log_created_at every time). Each batch commits on its own and is
    followed by a short sleep so the purge doesn't keep a primary core busy.

    Rows are only deleted if created_at is before the cutoff too, so ids that
    are not in created_at order are never deleted early. Old rows with an id
    above the last id found are picked up by the next run.
    """
    if oldest_allowed is None:
        oldest_allowed = arrow.now().shift(days=-EMAIL_LOG_RETENTION_DAYS)
    cutoff_time = oldest_allowed.isoformat()

    max_id = Session.execute(
        _LAST_ID_BEFORE_CUTOFF, {"cutoff_time": cutoff_time}
    ).scalar()
    min_id = Session.execute(_FIRST_ID).scalar()
    Session.commit()
    if max_id is None or min_id is None:
        LOG.i(f"No EmailLog older than {oldest_allowed} to delete")
        return 0

    LOG.i(
        f"Deleting EmailLog older than {oldest_allowed} with id in [{min_id}, {max_id}]"
    )
    total_deleted = 0
    batches_done = 0
    expected_batches = (max_id - min_id) // batch_size + 1
    start_id = min_id - 1
    while start_id < max_id:
        end_id = min(start_id + batch_size, max_id)
        # SET LOCAL only lasts until the commit below, so the timeout doesn't
        # leak to whatever reuses this connection afterwards.
        Session.execute(
            text(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
        )
        deleted = Session.execute(
            _DELETE_RANGE,
            {"start_id": start_id, "end_id": end_id, "cutoff_time": cutoff_time},
        ).rowcount
        Session.commit()
        total_deleted += deleted
        batches_done += 1
        start_id = end_id
        if batches_done % 20 == 0 or start_id >= max_id:
            LOG.i(
                f"[{batches_done}/{expected_batches}] Deleted {total_deleted} EmailLog entries"
            )
        if sleep_between_batches > 0 and start_id < max_id:
            time.sleep(sleep_between_batches)

    LOG.i(f"Deleted {total_deleted} EmailLog entries older than {oldest_allowed}")
    return total_deleted
