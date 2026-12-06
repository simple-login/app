"""Tests for the admin bulk coupon creation page."""

import re

from flask import url_for

from app.admin.coupon_bulk import MAX_COUPONS_PER_BATCH, generate_coupon_code
from app.db import Session
from app.models import AdminAuditLog, AuditLogActionEnum, Coupon, User
from tests.admin.test_custom_domain_search import login_admin
from tests.utils import create_new_user, random_token


CODE_RE = re.compile(r"^[A-HJKMNP-Z2-9]{4}(-[A-HJKMNP-Z2-9]{4}){3}$")


def test_generate_coupon_code_is_readable():
    codes = {generate_coupon_code() for _ in range(200)}

    assert len(codes) == 200
    for code in codes:
        assert CODE_RE.match(code), code


def _post(flask_client, **data):
    return flask_client.post(
        url_for("admin_coupon_bulk.index"), data=data, follow_redirects=True
    )


def test_page_loads_with_default_duration(flask_client):
    login_admin(flask_client)

    r = flask_client.get(url_for("admin_coupon_bulk.index"))

    assert r.status_code == 200
    assert b"Create coupons in bulk" in r.data
    assert b'name="nb_year" required type="number" value="1"' in r.data


def test_create_coupons(flask_client):
    admin = login_admin(flask_client)
    comment = f"bulk-{random_token(10)}"

    r = _post(flask_client, nb_coupons=3, nb_year=2, comment=comment)

    assert r.status_code == 200
    coupons = Coupon.filter_by(comment=comment).all()
    assert len(coupons) == 3
    assert len({c.code for c in coupons}) == 3
    for coupon in coupons:
        assert coupon.nb_year == 2
        assert coupon.is_giveaway is False
        assert coupon.used is False
        assert coupon.expires_date is None
        assert CODE_RE.match(coupon.code)
        assert coupon.code.encode() in r.data

    logs = (
        Session.query(AdminAuditLog)
        .filter_by(
            admin_user_id=admin.id,
            model="Coupon",
            action=AuditLogActionEnum.create_object.value,
        )
        .all()
    )
    assert {log.model_id for log in logs} == {c.id for c in coupons}


def test_create_coupons_default_duration_and_no_comment(flask_client):
    login_admin(flask_client)
    before_ids = {c.id for c in Coupon.all()}

    r = _post(flask_client, nb_coupons=1, nb_year=1, comment="  ")

    assert r.status_code == 200
    new_coupons = [c for c in Coupon.all() if c.id not in before_ids]
    assert len(new_coupons) == 1
    assert new_coupons[0].nb_year == 1
    assert new_coupons[0].comment is None


def test_reject_invalid_input(flask_client):
    login_admin(flask_client)
    before = Coupon.count()

    for data in (
        {"nb_coupons": 0, "nb_year": 1},
        {"nb_coupons": MAX_COUPONS_PER_BATCH + 1, "nb_year": 1},
        {"nb_coupons": 1, "nb_year": 0},
        {"nb_coupons": "abc", "nb_year": 1},
    ):
        r = _post(flask_client, **data)
        assert r.status_code == 200

    assert Coupon.count() == before


def test_non_admin_cannot_create(flask_client):
    user: User = create_new_user()
    flask_client.post(
        url_for("auth.login"),
        data={"email": user.email, "password": "password"},
        follow_redirects=True,
    )
    comment = f"bulk-{random_token(10)}"

    _post(flask_client, nb_coupons=2, nb_year=1, comment=comment)

    assert Coupon.filter_by(comment=comment).count() == 0
