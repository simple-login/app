from __future__ import annotations

import secrets
from typing import List

from flask import flash
from flask_admin import expose
from flask_login import current_user
from flask_wtf import FlaskForm
from wtforms import IntegerField, StringField, validators

from app.admin.base import BaseAdminView
from app.db import Session
from app.log import LOG
from app.models import AdminAuditLog, AuditLogActionEnum, Coupon

MAX_COUPONS_PER_BATCH = 1000
MAX_NB_YEAR = 10
# Uppercase letters and digits without look-alikes (0/O, 1/I/L), shown in
# groups of 4, for ex "K7QM-4XPA-9TRD-HW3N". 16 chars from 31 symbols is ~79
# bits of entropy, enough to make codes unguessable.
COUPON_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
COUPON_CODE_GROUPS = 4
COUPON_CODE_GROUP_SIZE = 4


class BulkCouponForm(FlaskForm):
    nb_coupons = IntegerField(
        "Number of coupons",
        validators=[
            validators.InputRequired(),
            validators.NumberRange(min=1, max=MAX_COUPONS_PER_BATCH),
        ],
    )
    nb_year = IntegerField(
        "Duration (years)",
        default=1,
        validators=[
            validators.InputRequired(),
            validators.NumberRange(min=1, max=MAX_NB_YEAR),
        ],
    )
    comment = StringField("Comment", validators=[validators.Optional()])


def generate_coupon_code() -> str:
    return "-".join(
        "".join(
            secrets.choice(COUPON_CODE_ALPHABET) for _ in range(COUPON_CODE_GROUP_SIZE)
        )
        for _ in range(COUPON_CODE_GROUPS)
    )


def create_coupons(
    admin_user_id: int, nb_coupons: int, nb_year: int, comment: str | None
) -> List[Coupon]:
    coupons = [
        Coupon.create(
            code=generate_coupon_code(),
            nb_year=nb_year,
            comment=comment,
            is_giveaway=False,
        )
        for _ in range(nb_coupons)
    ]
    Session.flush()

    for coupon in coupons:
        AdminAuditLog.create(
            admin_user_id=admin_user_id,
            model=Coupon.__name__,
            model_id=coupon.id,
            action=AuditLogActionEnum.create_object.value,
            data={
                "code": coupon.code,
                "nb_year": nb_year,
                "comment": comment,
                "is_giveaway": False,
                "bulk": True,
            },
        )
    Session.commit()
    return coupons


class BulkCouponAdmin(BaseAdminView):
    @expose("/", methods=["GET", "POST"])
    def index(self):
        form = BulkCouponForm()
        coupons: List[Coupon] = []

        if form.validate_on_submit():
            comment = (form.comment.data or "").strip() or None
            coupons = create_coupons(
                admin_user_id=current_user.id,
                nb_coupons=form.nb_coupons.data,
                nb_year=form.nb_year.data,
                comment=comment,
            )
            LOG.i(
                f"Admin {current_user} created {len(coupons)} coupons "
                f"for {form.nb_year.data} year(s), comment: {comment}"
            )
            flash(f"Created {len(coupons)} coupons", "success")

        return self.render(
            "admin/coupon_bulk.html",
            form=form,
            coupons=coupons,
            max_coupons=MAX_COUPONS_PER_BATCH,
            max_nb_year=MAX_NB_YEAR,
        )
