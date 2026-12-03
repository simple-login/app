import arrow

from app.db import Session
from app.models import Alias, Contact, EmailLog
from tasks.cleanup_old_email_logs import cleanup_old_email_logs
from tests.utils import create_new_user, random_token


def _create_logs(created_ats: list[arrow.Arrow]) -> list[int]:
    user = create_new_user()
    alias = Alias.create_new_random(user)
    contact = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=f"{random_token()}@example.com",
        reply_email=f"{random_token()}@sl.lan",
        flush=True,
    )
    ids = [
        EmailLog.create(
            user_id=user.id,
            contact_id=contact.id,
            alias_id=alias.id,
            created_at=created_at,
            flush=True,
        ).id
        for created_at in created_ats
    ]
    Session.commit()
    return ids


def _existing(ids: list[int]) -> set[int]:
    return {row.id for row in EmailLog.filter(EmailLog.id.in_(ids)).all()}


def test_cleanup_old_email_logs_deletes_only_rows_before_cutoff():
    now = arrow.now()
    cutoff = now.shift(days=-14)
    old_ids = _create_logs([now.shift(days=-20 + i) for i in range(5)])
    new_ids = _create_logs([now.shift(days=-10), now])

    deleted = cleanup_old_email_logs(cutoff, batch_size=2, sleep_between_batches=0)

    assert deleted >= len(old_ids)
    assert _existing(old_ids) == set()
    assert _existing(new_ids) == set(new_ids)


def test_cleanup_old_email_logs_keeps_new_rows_inside_the_id_range():
    # A recent row whose id falls between two old rows must survive.
    now = arrow.now()
    ids = _create_logs([now.shift(days=-30), now.shift(days=-1), now.shift(days=-29)])

    cleanup_old_email_logs(now.shift(days=-14), batch_size=1, sleep_between_batches=0)

    assert _existing(ids) == {ids[1]}


def test_cleanup_old_email_logs_nothing_to_delete():
    now = arrow.now()
    ids = _create_logs([now])

    cleanup_old_email_logs(now.shift(days=-3650), sleep_between_batches=0)

    assert _existing(ids) == set(ids)
