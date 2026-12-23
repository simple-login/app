"""SMTP-level health and readiness probes for the email handler.

The email handler is an aiosmtpd server, so it cannot serve an
HTTP endpoint. Orchestrators instead issue ``RCPT TO:<health@probe.invalid>``
or ``RCPT TO:<ready@probe.invalid>`` (the defaults of ``EMAIL_HANDLER_HEALTH_ADDRESS``
and ``EMAIL_HANDLER_READY_ADDRESS``); the reply carries a marker that a plain
SMTP server would never produce (see ``scripts/smtp_probe.py``).
"""

from sqlalchemy import text

from app.db import Session

HEALTH_OK = "250 2.0.0 SL-PROBE HEALTH OK"
READY_OK = "250 2.0.0 SL-PROBE READY OK"
READY_FAIL = "451 4.3.0 SL-PROBE READY FAIL"


def database_check() -> None:
    """Run ``SELECT 1`` on its own connection from the mail path's pool.

    It runs on the event loop between emails, so it must not touch the
    thread's ``Session``: the connection is returned to the pool right away.
    """
    with Session.get_bind().connect() as connection:
        connection.execute(text("SELECT 1"))
