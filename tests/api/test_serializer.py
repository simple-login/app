from app.api.serializer import (
    get_alias_infos_with_pagination_v3,
    get_alias_info_v3,
    AliasInfo,
)
from app.alias_delete import move_alias_to_trash
from app.config import PAGE_LIMIT
from app.db import Session
from app.models import Alias, Mailbox, Contact, EmailLog
from tests.utils import create_new_user, random_email

from typing import List


def test_get_alias_infos_with_pagination_v3():
    user = create_new_user()

    # user has 1 alias that's automatically created when the account is created
    alias_infos = get_alias_infos_with_pagination_v3(user)
    assert len(alias_infos) == 1
    alias_info = alias_infos[0]

    alias = Alias.filter_by(user_id=user.id).first()
    assert alias_info.alias == alias
    assert alias_info.mailbox == user.default_mailbox
    assert alias_info.mailboxes == [user.default_mailbox]
    assert alias_info.nb_forward == 0
    assert alias_info.nb_blocked == 0
    assert alias_info.nb_reply == 0
    assert alias_info.latest_email_log is None
    assert alias_info.latest_contact is None


def test_get_alias_infos_with_pagination_v3_query_alias_email():
    """test the query on the alias email"""
    user = create_new_user()

    alias = Alias.filter_by(user_id=user.id).first()

    alias_infos = get_alias_infos_with_pagination_v3(user, query=alias.email)
    assert len(alias_infos) == 1

    alias_infos = get_alias_infos_with_pagination_v3(user, query="no match")
    assert len(alias_infos) == 0


def test_get_alias_infos_with_pagination_v3_query_alias_mailbox():
    """test the query on the alias mailbox email"""
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    alias_infos = get_alias_infos_with_pagination_v3(user, mailbox_id=alias.mailbox_id)
    assert len(alias_infos) == 1


def test_get_alias_infos_with_pagination_v3_query_alias_mailboxes():
    """test the query on the alias additional mailboxes"""
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    mb = Mailbox.create(user_id=user.id, email=random_email())
    alias._mailboxes.append(mb)
    Session.commit()

    alias_infos = get_alias_infos_with_pagination_v3(user, mailbox_id=mb.id)
    assert len(alias_infos) == 1

    alias_infos = get_alias_infos_with_pagination_v3(user, query=alias.email)
    assert len(alias_infos) == 1


def test_get_alias_infos_with_pagination_v3_query_alias_note():
    """test the query on the alias note"""
    user = create_new_user()

    alias = Alias.filter_by(user_id=user.id).first()
    alias.note = "test note"
    Session.commit()

    alias_infos = get_alias_infos_with_pagination_v3(user, query="test note")
    assert len(alias_infos) == 1


def test_get_alias_infos_with_pagination_v3_query_alias_name():
    """test the query on the alias name"""
    user = create_new_user()

    alias = Alias.filter_by(user_id=user.id).first()
    alias.name = "Test Name"
    Session.commit()

    alias_infos = get_alias_infos_with_pagination_v3(user, query="test name")
    assert len(alias_infos) == 1


def test_get_alias_infos_with_pagination_v3_no_duplicate():
    """When an alias belongs to multiple mailboxes, make sure get_alias_infos_with_pagination_v3
    returns no duplicates
    """
    user = create_new_user()

    alias = Alias.first()
    mb = Mailbox.create(user_id=user.id, email=random_email())
    alias._mailboxes.append(mb)
    Session.commit()

    alias_infos = get_alias_infos_with_pagination_v3(user)
    assert len(alias_infos) == 1


def test_get_alias_infos_with_pagination_v3_no_duplicate_when_empty_contact():
    """
    Make sure an alias is returned once when it has 2 contacts that have no email log activity
    """
    user = create_new_user()
    alias = Alias.first()

    Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email="rep@sl.lan",
    )

    Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email="rep2@sl.lan",
    )

    alias_infos = get_alias_infos_with_pagination_v3(user)
    assert len(alias_infos) == 1


def test_get_alias_infos_pinned_alias():
    """Different scenarios with pinned alias"""
    user = create_new_user()

    # to have 3 pages: 2*PAGE_LIMIT + the alias automatically created for a new account
    for _ in range(2 * PAGE_LIMIT):
        Alias.create_new_random(user)

    first_alias = Alias.filter_by(user_id=user.id).order_by(Alias.id).first()

    # should return PAGE_LIMIT alias
    alias_infos = get_alias_infos_with_pagination_v3(user)
    assert len(alias_infos) == PAGE_LIMIT
    # make sure first_alias is not returned as the default order is alias creation date
    assert first_alias not in [ai.alias for ai in alias_infos]

    # pin the first alias
    first_alias.pinned = True
    Session.commit()

    alias_infos = get_alias_infos_with_pagination_v3(user)
    # now first_alias is the first result
    assert first_alias == alias_infos[0].alias
    # and the page size is still the same
    assert len(alias_infos) == PAGE_LIMIT

    # pinned alias isn't included in the search
    alias_infos = get_alias_infos_with_pagination_v3(user, query="no match")
    assert len(alias_infos) == 0


def test_get_alias_infos_with_no_last_email_log():
    user = create_new_user()
    alias_infos = get_alias_infos_with_pagination_v3(user)
    assert len(alias_infos) == 1
    row = alias_infos[0]
    assert row.alias.id == user.newsletter_alias_id
    assert row.latest_contact is None
    assert row.latest_email_log is None


def test_get_alias_infos_with_email_log_no_contact():
    user = create_new_user()
    contact = Contact.create(
        user_id=user.id,
        alias_id=user.newsletter_alias_id,
        website_email=random_email(),
        reply_email=random_email(),
        flush=True,
    )
    Contact.create(
        user_id=user.id,
        alias_id=user.newsletter_alias_id,
        website_email=random_email(),
        reply_email=random_email(),
        flush=True,
    )
    EmailLog.create(
        user_id=user.id,
        alias_id=user.newsletter_alias_id,
        contact_id=contact.id,
        commit=True,
    )
    alias_infos = get_alias_infos_with_pagination_v3(user)
    assert len(alias_infos) == 1
    row = alias_infos[0]
    assert row.alias.id == user.newsletter_alias_id
    assert row.latest_contact is not None
    assert row.latest_contact.id == contact.id
    assert row.latest_email_log is not None
    alias = Alias.get(id=user.newsletter_alias_id)
    assert row.latest_email_log.id == alias.last_email_log_id


def test_get_alias_infos_with_pagination_v3_does_not_include_trashed():
    user = create_new_user()
    trashed_alias = Alias.create_new_random(user)
    move_alias_to_trash(trashed_alias, user, commit=True)

    # user has 1 alias that's automatically created when the account is created
    alias_infos: List[AliasInfo] = get_alias_infos_with_pagination_v3(user)
    assert len(alias_infos) == 1
    assert alias_infos[0].alias.id != trashed_alias.id


def test_get_alias_infos_activity_counts_per_alias():
    user = create_new_user()
    alias = Alias.create_new_random(user)
    other_alias = Alias.create_new_random(user)
    Session.flush()

    def add_logs(target: Alias, nb_reply: int, nb_blocked: int, nb_forward: int):
        contact = Contact.create(
            user_id=user.id,
            alias_id=target.id,
            website_email=random_email(),
            reply_email=random_email(),
            flush=True,
        )
        for is_reply, blocked, count in (
            (True, False, nb_reply),
            (False, True, nb_blocked),
            (False, False, nb_forward),
        ):
            for _ in range(count):
                EmailLog.create(
                    user_id=user.id,
                    alias_id=target.id,
                    contact_id=contact.id,
                    is_reply=is_reply,
                    blocked=blocked,
                    flush=True,
                )

    add_logs(alias, nb_reply=2, nb_blocked=3, nb_forward=4)
    add_logs(other_alias, nb_reply=1, nb_blocked=0, nb_forward=5)
    Session.commit()

    expected = {
        alias.id: (2, 3, 4),
        other_alias.id: (1, 0, 5),
        user.newsletter_alias_id: (0, 0, 0),
    }

    def counters(info: AliasInfo):
        return info.nb_reply, info.nb_blocked, info.nb_forward

    infos = get_alias_infos_with_pagination_v3(user)
    assert {info.alias.id: counters(info) for info in infos} == expected

    for alias_id, alias_counters in expected.items():
        assert counters(get_alias_info_v3(user, alias_id)) == alias_counters

    # Walk single-alias pages: each page carries its own alias's counters
    seen = {}
    for page_id in range(len(expected)):
        page = get_alias_infos_with_pagination_v3(
            user, page_id=page_id, sort="a2z", page_limit=1, page_size=1
        )
        assert len(page) == 1
        seen[page[0].alias.id] = counters(page[0])
    assert seen == expected


def test_get_alias_info_v3_other_user_alias():
    user = create_new_user()
    other = create_new_user()
    assert get_alias_info_v3(user, other.newsletter_alias_id) is None
