import sqlalchemy as sa
import arrow

import cron
from app.db import Session
from app.mail_sender import mail_sender
from app.models import (
    CoinbaseSubscription,
    ApiToCookieToken,
    ApiKey,
    ManualSubscription,
    PartnerSubscription,
    Subscription,
    User,
    PlanEnum,
    UserAuditLog,
)
from app.user_audit_log_utils import UserAuditLogAction
from tests.utils import create_new_user, create_partner_linked_user, random_token


def _stored_emails_for(user: User) -> list:
    return [e for e in mail_sender.get_stored_emails() if e.envelope_to == user.email]


def _create_partner_subscription(user, partner_user, end_at=None, lifetime=False):
    return PartnerSubscription.create(
        partner_user_id=partner_user.id,
        end_at=end_at,
        lifetime=lifetime,
        commit=True,
    )


def _create_cancelled_paddle_sub(user):
    Subscription.create(
        user_id=user.id,
        cancel_url="cancel_url",
        update_url="update_url",
        subscription_id=random_token(10),
        event_time=arrow.now(),
        next_bill_date=arrow.now().shift(days=2).date(),
        cancelled=True,
        plan=PlanEnum.yearly,
        commit=True,
    )


@mail_sender.store_emails_test_decorator
def test_notify_premium_end_sends_without_partner_sub(flask_client):
    """control: cancelled Paddle sub ending in 2 days -> 1 reminder"""
    user = create_new_user()
    _create_cancelled_paddle_sub(user)
    cron.notify_premium_end()
    assert len(_stored_emails_for(user)) == 1


@mail_sender.store_emails_test_decorator
def test_notify_premium_end_suppressed_by_active_partner_sub(flask_client):
    user, partner_user = create_partner_linked_user()
    _create_partner_subscription(user, partner_user, end_at=arrow.now().shift(days=30))
    _create_cancelled_paddle_sub(user)
    cron.notify_premium_end()
    assert len(_stored_emails_for(user)) == 0


@mail_sender.store_emails_test_decorator
def test_notify_premium_end_not_suppressed_by_expired_partner_sub(flask_client):
    """partner sub expired past the 14-day grace period does not suppress"""
    user, partner_user = create_partner_linked_user()
    _create_partner_subscription(user, partner_user, end_at=arrow.now().shift(days=-30))
    _create_cancelled_paddle_sub(user)
    cron.notify_premium_end()
    assert len(_stored_emails_for(user)) == 1


@mail_sender.store_emails_test_decorator
def test_notify_manual_sub_end_sends_without_partner_sub(flask_client):
    user = create_new_user()
    ManualSubscription.create(
        user_id=user.id,
        end_at=arrow.now().shift(days=13, hours=12),
        commit=True,
    )
    cron.notify_manual_sub_end()
    assert len(_stored_emails_for(user)) == 1


@mail_sender.store_emails_test_decorator
def test_notify_manual_sub_end_suppressed_by_active_partner_sub(flask_client):
    user, partner_user = create_partner_linked_user()
    _create_partner_subscription(user, partner_user, end_at=arrow.now().shift(days=30))
    ManualSubscription.create(
        user_id=user.id,
        end_at=arrow.now().shift(days=13, hours=12),
        commit=True,
    )
    cron.notify_manual_sub_end()
    assert len(_stored_emails_for(user)) == 0


@mail_sender.store_emails_test_decorator
def test_notify_manual_sub_end_suppressed_by_lifetime_partner_sub(flask_client):
    user, partner_user = create_partner_linked_user()
    _create_partner_subscription(user, partner_user, end_at=None, lifetime=True)
    ManualSubscription.create(
        user_id=user.id,
        end_at=arrow.now().shift(days=3, hours=12),
        commit=True,
    )
    cron.notify_manual_sub_end()
    assert len(_stored_emails_for(user)) == 0


@mail_sender.store_emails_test_decorator
def test_notify_manual_sub_end_not_suppressed_by_expired_partner_sub(flask_client):
    user, partner_user = create_partner_linked_user()
    _create_partner_subscription(user, partner_user, end_at=arrow.now().shift(days=-30))
    ManualSubscription.create(
        user_id=user.id,
        end_at=arrow.now().shift(days=13, hours=12),
        commit=True,
    )
    cron.notify_manual_sub_end()
    assert len(_stored_emails_for(user)) == 1


@mail_sender.store_emails_test_decorator
def test_notify_manual_sub_end_control_no_assertion_free(flask_client):
    """real assertions for the previous assertion-free test setup"""
    user = create_new_user()
    CoinbaseSubscription.create(
        user_id=user.id, end_at=arrow.now().shift(days=13, hours=12), commit=True
    )
    cron.notify_manual_sub_end()
    assert len(_stored_emails_for(user)) == 1


@mail_sender.store_emails_test_decorator
def test_notify_coinbase_sub_end_suppressed_by_active_partner_sub(flask_client):
    user, partner_user = create_partner_linked_user()
    _create_partner_subscription(user, partner_user, end_at=arrow.now().shift(days=30))
    CoinbaseSubscription.create(
        user_id=user.id, end_at=arrow.now().shift(days=13, hours=12), commit=True
    )
    cron.notify_manual_sub_end()
    assert len(_stored_emails_for(user)) == 0


@mail_sender.store_emails_test_decorator
def test_notify_coinbase_sub_end_not_suppressed_by_expired_partner_sub(flask_client):
    user, partner_user = create_partner_linked_user()
    _create_partner_subscription(user, partner_user, end_at=arrow.now().shift(days=-30))
    CoinbaseSubscription.create(
        user_id=user.id, end_at=arrow.now().shift(days=3, hours=12), commit=True
    )
    cron.notify_manual_sub_end()
    assert len(_stored_emails_for(user)) == 1


def test_cleanup_tokens(flask_client):
    user = create_new_user()
    api_key = ApiKey.create(
        user_id=user.id,
        commit=True,
    )
    id_to_clean = ApiToCookieToken.create(
        user_id=user.id,
        api_key_id=api_key.id,
        commit=True,
        created_at=arrow.now().shift(days=-1),
    ).id

    id_to_keep = ApiToCookieToken.create(
        user_id=user.id,
        api_key_id=api_key.id,
        commit=True,
    ).id
    cron.delete_expired_tokens()
    assert ApiToCookieToken.get(id_to_clean) is None
    assert ApiToCookieToken.get(id_to_keep) is not None


def test_cleanup_users():
    u_delete_none_id = create_new_user().id
    u_delete_grace_has_expired = create_new_user()
    u_delete_grace_has_expired_id = u_delete_grace_has_expired.id
    u_delete_grace_has_not_expired = create_new_user()
    u_delete_grace_has_not_expired_id = u_delete_grace_has_not_expired.id
    now = arrow.now()
    u_delete_grace_has_expired.delete_on = now.shift(days=-(cron.DELETE_GRACE_DAYS + 1))
    u_delete_grace_has_not_expired.delete_on = now.shift(
        days=-(cron.DELETE_GRACE_DAYS - 1)
    )
    Session.flush()
    cron.clear_users_scheduled_to_be_deleted()
    assert User.get(u_delete_none_id) is not None
    assert User.get(u_delete_grace_has_not_expired_id) is not None
    assert User.get(u_delete_grace_has_expired_id) is None
    audit_log = UserAuditLog.get_by(
        user_id=u_delete_grace_has_expired_id,
        action=UserAuditLogAction.DeleteUser.value,
    )
    assert audit_log is not None
    assert "Deleted by: scheduled deletion cron" in audit_log.message
    assert (
        f"the {cron.DELETE_GRACE_DAYS} days grace period has expired"
        in audit_log.message
    )


def _create_expired_user_id() -> int:
    user = create_new_user()
    user.delete_on = arrow.now().shift(days=-(cron.DELETE_GRACE_DAYS + 1))
    Session.commit()
    return user.id


def _deleted_audit_log(user_id: int):
    return UserAuditLog.get_by(
        user_id=user_id, action=UserAuditLogAction.DeleteUser.value
    )


def _run_cleanup_with_interference(monkeypatch, interfere) -> None:
    """Run the cron; `interfere` is called once, during the first user's audit."""
    original = cron.emit_user_deleted_audit_log
    calls = []

    def wrapper(*args, **kwargs):
        if not calls:
            calls.append(1)
            interfere()
        return original(*args, **kwargs)

    monkeypatch.setattr(cron, "emit_user_deleted_audit_log", wrapper)
    cron.clear_users_scheduled_to_be_deleted()


def test_cleanup_users_candidate_vanishes_during_run(flask_client, monkeypatch):
    first, vanishing, last = (_create_expired_user_id() for _ in range(3))

    def remove_candidate():
        Session.execute(sa.text("DELETE FROM users WHERE id = :id"), {"id": vanishing})

    _run_cleanup_with_interference(monkeypatch, remove_candidate)

    assert User.get(first) is None
    assert User.get(last) is None
    assert _deleted_audit_log(first) is not None
    assert _deleted_audit_log(last) is not None
    assert _deleted_audit_log(vanishing) is None


def test_cleanup_users_candidate_cancelled_during_run(flask_client, monkeypatch):
    first, cancelled, last = (_create_expired_user_id() for _ in range(3))

    def cancel_deletion():
        User.get(cancelled).delete_on = None
        Session.flush()

    _run_cleanup_with_interference(monkeypatch, cancel_deletion)

    assert User.get(first) is None
    assert User.get(last) is None
    assert User.get(cancelled) is not None
    assert _deleted_audit_log(cancelled) is None


def test_cleanup_users_dry_run(flask_client):
    user_id = _create_expired_user_id()
    cron.clear_users_scheduled_to_be_deleted(dry_run=True)
    assert User.get(user_id) is not None
    assert _deleted_audit_log(user_id) is None
