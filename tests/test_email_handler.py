import arrow
import base64
import pytest
import random
import re
from aiosmtpd.smtp import Envelope
from email import message_from_bytes
from email.message import EmailMessage
from email.utils import getaddresses
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import List

import email_handler
from app import config
from app.config import EMAIL_DOMAIN, ALERT_DMARC_FAILED_REPLY_PHASE
from app.db import Session
from app.email import headers, status
from app.email_utils import generate_verp_email, get_noreply_email
from app.mail_sender import mail_sender
from app.message_utils import message_to_bytes
from app.models import (
    Alias,
    CustomDomain,
    IgnoredEmail,
    EmailLog,
    Notification,
    VerpType,
    Contact,
    SentAlert,
    MessageIDMatching,
    AuthorizedAddress,
)
from app.utils import random_string, canonicalize_email
from email_handler import (
    should_ignore,
    is_automatic_out_of_office,
)
from tests.utils import load_eml_file, create_new_user, random_email


def test_should_ignore(flask_client):
    IgnoredEmail.filter_by(rcpt_to="rcpt_to").delete()

    assert should_ignore("mail_from", []) is False

    assert not should_ignore("mail_from", ["rcpt_to"])
    IgnoredEmail.create(mail_from="mail_from", rcpt_to="rcpt_to", commit=True)
    assert should_ignore("mail_from", ["rcpt_to"])


def test_is_automatic_out_of_office():
    msg = EmailMessage()
    assert not is_automatic_out_of_office(msg)

    msg[headers.AUTO_SUBMITTED] = "auto-replied"
    assert is_automatic_out_of_office(msg)

    del msg[headers.AUTO_SUBMITTED]
    assert not is_automatic_out_of_office(msg)

    msg[headers.AUTO_SUBMITTED] = "auto-generated"
    assert is_automatic_out_of_office(msg)


def test_dmarc_forward_quarantine(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    msg = load_eml_file("dmarc_quarantine.eml", {"alias_email": alias.email})
    envelope = Envelope()
    envelope.mail_from = msg["from"]
    envelope.rcpt_tos = [msg["to"]]
    result = email_handler.handle(envelope, msg)
    assert result == status.E215
    email_logs = (
        EmailLog.filter_by(user_id=user.id, alias_id=alias.id)
        .order_by(EmailLog.id.desc())
        .all()
    )
    assert len(email_logs) == 1
    email_log = email_logs[0]
    assert email_log.blocked
    assert email_log.refused_email_id
    notifications = Notification.filter_by(user_id=user.id).all()
    assert len(notifications) == 1
    assert f"{alias.email} has a new mail in quarantine" == notifications[0].title


def test_gmail_dmarc_softfail(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    msg = load_eml_file("dmarc_gmail_softfail.eml", {"alias_email": alias.email})
    envelope = Envelope()
    envelope.mail_from = msg["from"]
    envelope.rcpt_tos = [msg["to"]]
    result = email_handler.handle(envelope, msg)
    assert result == status.E200
    # Enable when we can verify that the actual message sent has this content
    # payload = msg.get_payload()
    # assert payload.find("failed anti-phishing checks") > -1


def test_prevent_5xx_from_spf(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    msg = load_eml_file(
        "5xx_overwrite_spf.eml",
        {"alias_email": alias.email, "spf_result": "R_SPF_FAIL"},
    )
    envelope = Envelope()
    envelope.mail_from = msg["from"]
    # Ensure invalid email log
    envelope.rcpt_tos = [generate_verp_email(VerpType.bounce_forward, 99999999999999)]
    result = email_handler.MailHandler()._handle(envelope, msg)
    assert status.E216 == result


def test_preserve_5xx_with_valid_spf(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    msg = load_eml_file(
        "5xx_overwrite_spf.eml",
        {"alias_email": alias.email, "spf_result": "R_SPF_ALLOW"},
    )
    envelope = Envelope()
    envelope.mail_from = msg["from"]
    # Ensure invalid email log
    envelope.rcpt_tos = [generate_verp_email(VerpType.bounce_forward, 99999999999999)]
    result = email_handler.MailHandler()._handle(envelope, msg)
    assert status.E512 == result


def test_preserve_5xx_with_no_header(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    msg = load_eml_file(
        "no_spamd_header.eml",
        {"alias_email": alias.email},
    )
    envelope = Envelope()
    envelope.mail_from = msg["from"]
    # Ensure invalid email log
    envelope.rcpt_tos = [generate_verp_email(VerpType.bounce_forward, 99999999999999)]
    result = email_handler.MailHandler()._handle(envelope, msg)
    assert status.E512 == result


def test_reply_rejected_for_unverified_custom_domain(flask_client):
    user = create_new_user()
    domain = CustomDomain.create(
        user_id=user.id,
        domain=f"{random_string()}.example.com",
        verified=False,
        commit=True,
    )
    alias = Alias.create(
        user_id=user.id,
        email=f"{random_string()}@{domain.domain}",
        mailbox_id=user.default_mailbox_id,
        custom_domain_id=domain.id,
        commit=True,
    )
    contact = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email="sender@external.com",
        reply_email=f"{random_string()}@{EMAIL_DOMAIN}",
        commit=True,
    )
    msg = load_eml_file(
        "dmarc_reply_check.eml",
        {
            "alias_email": alias.email,
            "contact_email": contact.reply_email,
            "dmarc_result": "DMARC_POLICY_ALLOW",
        },
    )
    envelope = Envelope()
    envelope.mail_from = alias.email
    envelope.rcpt_tos = [contact.reply_email]
    result = email_handler.handle(envelope, msg)
    assert result == status.E520


def test_forward_rejected_for_unverified_custom_domain(flask_client):
    user = create_new_user()
    domain = CustomDomain.create(
        user_id=user.id,
        domain=f"{random_string()}.example.com",
        verified=False,
        commit=True,
    )
    alias = Alias.create(
        user_id=user.id,
        email=f"{random_string()}@{domain.domain}",
        mailbox_id=user.default_mailbox_id,
        custom_domain_id=domain.id,
        commit=True,
    )
    msg = load_eml_file("dmarc_allow.eml", {"alias_email": alias.email})
    envelope = Envelope()
    envelope.mail_from = "sender@external.com"
    envelope.rcpt_tos = [alias.email]
    result = email_handler.handle(envelope, msg)
    assert result == status.E520


def generate_dmarc_result() -> List:
    return ["DMARC_POLICY_QUARANTINE", "DMARC_POLICY_REJECT", "DMARC_POLICY_SOFTFAIL"]


@pytest.mark.parametrize("dmarc_result", generate_dmarc_result())
def test_dmarc_reply_quarantine(flask_client, dmarc_result):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    Session.commit()
    contact = Contact.create(
        user_id=alias.user_id,
        alias_id=alias.id,
        website_email="random-{}@nowhere.net".format(int(random.random())),
        name="Name {}".format(int(random.random())),
        reply_email="random-{}@{}".format(random.random(), EMAIL_DOMAIN),
    )
    Session.commit()
    msg = load_eml_file(
        "dmarc_reply_check.eml",
        {
            "alias_email": alias.email,
            "contact_email": contact.reply_email,
            "dmarc_result": dmarc_result,
        },
    )
    envelope = Envelope()
    envelope.mail_from = msg["from"]
    envelope.rcpt_tos = [msg["to"]]
    result = email_handler.handle(envelope, msg)
    assert result == status.E215
    alerts = SentAlert.filter_by(
        user_id=user.id, alert_type=ALERT_DMARC_FAILED_REPLY_PHASE
    ).all()
    assert len(alerts) == 1


def test_add_alias_to_header_if_needed():
    msg = EmailMessage()
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()

    assert msg[headers.TO] is None

    email_handler.add_alias_to_header_if_needed(msg, alias)

    assert msg[headers.TO] == alias.email


def test_append_alias_to_header_if_needed_existing_to():
    msg = EmailMessage()
    original_to = "noone@nowhere.no"
    msg[headers.TO] = original_to
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    email_handler.add_alias_to_header_if_needed(msg, alias)
    assert msg[headers.TO] == f"{original_to}, {alias.email}"


def test_avoid_add_to_header_already_present():
    msg = EmailMessage()
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    msg[headers.TO] = alias.email
    email_handler.add_alias_to_header_if_needed(msg, alias)
    assert msg[headers.TO] == alias.email


@pytest.mark.parametrize(
    "address, header_values, expected",
    [
        ("a@x.com", ["a@x.com"], True),
        ("a@x.com", ["A@X.COM"], True),
        ("a@x.com", ['"A@x.com" <A@x.com>'], True),
        ("a@x.com", ["other@x.com", "a@x.com"], True),
        ("A@x.com", ["a@x.com"], True),
        ("a@x.com", ["extra@x.com"], False),
        ("a@x.com", ['"a@x.com" <other@nowhere.no>'], False),
        ("a@x.com", [None, ""], False),
        ("a@x.com", [], False),
    ],
)
def test_address_in_headers(address, header_values, expected):
    assert email_handler.address_in_headers(address, header_values) is expected


def test_avoid_add_to_header_already_present_in_cc():
    msg = EmailMessage()
    create_new_user()
    alias = Alias.first()
    msg[headers.CC] = alias.email
    email_handler.add_alias_to_header_if_needed(msg, alias)
    assert msg[headers.TO] is None
    assert msg[headers.CC] == alias.email


@pytest.mark.parametrize(
    "template", ['"{u}" <{u}>', "<{u}>", '"{u}" <{local}@{domain}>']
)
def test_avoid_add_to_header_already_present_uppercase(template):
    msg = EmailMessage()
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    local, domain = alias.email.split("@")
    msg[headers.TO] = template.format(
        u=alias.email.upper(), local=local.upper(), domain=domain
    )
    original = msg[headers.TO]
    email_handler.add_alias_to_header_if_needed(msg, alias)
    assert msg[headers.TO] == original
    assert len(getaddresses([msg[headers.TO]])) == 1


def test_avoid_add_to_header_already_present_in_cc_uppercase():
    msg = EmailMessage()
    create_new_user()
    alias = Alias.first()
    msg[headers.CC] = alias.email.upper()
    email_handler.add_alias_to_header_if_needed(msg, alias)
    assert msg[headers.TO] is None


def test_add_to_header_when_alias_only_in_display_name():
    msg = EmailMessage()
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    msg[headers.TO] = f'"{alias.email}" <other@nowhere.no>'
    email_handler.add_alias_to_header_if_needed(msg, alias)
    addrs = [a for _, a in getaddresses([msg[headers.TO]])]
    assert addrs == ["other@nowhere.no", alias.email]


def test_add_to_header_when_alias_is_substring_of_longer_address():
    msg = EmailMessage()
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    msg[headers.TO] = f"extra{alias.email}"
    email_handler.add_alias_to_header_if_needed(msg, alias)
    addrs = [a for _, a in getaddresses([msg[headers.TO]])]
    assert addrs == [f"extra{alias.email}", alias.email]


def test_forward_uppercase_to_header_lists_alias_once():
    msg = EmailMessage()
    user = create_new_user()
    alias = Alias.filter_by(user_id=user.id).first()
    upper = alias.email.upper()
    msg[headers.TO] = f'"{upper}" <{upper}>'
    email_handler.replace_header_when_forward(msg, alias, headers.TO)
    email_handler.add_alias_to_header_if_needed(msg, alias)
    addrs = getaddresses([str(msg[headers.TO])])
    assert len(addrs) == 1
    assert addrs[0][1].lower() == alias.email


def test_email_sent_to_noreply(flask_client):
    msg = EmailMessage()
    envelope = Envelope()
    envelope.mail_from = "from@domain.lan"
    envelope.rcpt_tos = [get_noreply_email()]
    result = email_handler.handle(envelope, msg)
    assert result == status.E200


def test_email_sent_to_noreplies(flask_client):
    msg = EmailMessage()
    envelope = Envelope()
    envelope.mail_from = "from@domain.lan"
    original_noreplies = config.NOREPLIES
    config.NOREPLIES = ["other-no-reply@sl.lan"]
    try:
        envelope.rcpt_tos = ["other-no-reply@sl.lan"]
        result = email_handler.handle(envelope, msg)
        assert result == status.E200

        # default NOREPLY isn't in NOREPLIES anymore — should not be treated as noreply
        envelope.rcpt_tos = [get_noreply_email()]
        result = email_handler.handle(envelope, msg)
        assert result != status.E200
    finally:
        config.NOREPLIES = original_noreplies


def test_references_header(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    msg = load_eml_file("reference_encoded.eml", {"alias_email": alias.email})
    envelope = Envelope()
    envelope.mail_from = "somewhere@rainbow.com"
    envelope.rcpt_tos = [alias.email]
    result = email_handler.handle(envelope, msg)
    assert result == status.E200


@mail_sender.store_emails_test_decorator
def test_replace_contacts_and_user_in_reply_phase(flask_client):
    user = create_new_user()
    user.replace_reverse_alias = True
    alias = Alias.create_new_random(user)
    Session.flush()
    contact = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email=f"{random.random()}@{EMAIL_DOMAIN}",
        commit=True,
    )
    contact_real_mail = contact.website_email
    contact2 = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email=f"{random.random()}@{EMAIL_DOMAIN}",
        commit=True,
    )
    contact2_real_mail = contact2.website_email
    msg = load_eml_file(
        "replacement_on_reply_phase.eml",
        {
            "contact_reply_email": contact.reply_email,
            "other_contact_reply_email": contact2.reply_email,
        },
    )
    envelope = Envelope()
    envelope.mail_from = alias.mailbox.email
    envelope.rcpt_tos = [contact.reply_email]
    result = email_handler.handle(envelope, msg)
    assert result == status.E200
    sent_mails = mail_sender.get_stored_emails()
    assert len(sent_mails) == 1
    payload = sent_mails[0].msg.get_payload()[0].get_payload()
    assert payload.find("Contact is {}".format(contact_real_mail)) > -1
    assert payload.find("Other contact is {}".format(contact2_real_mail)) > -1


@mail_sender.store_emails_test_decorator
def test_send_email_from_non_canonical_address_on_reply(flask_client):
    email_address = f"{random_string(10)}.suf@gmail.com"
    user = create_new_user(email=canonicalize_email(email_address))
    alias = Alias.create_new_random(user)
    Session.commit()
    contact = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email=f"{random_string(10)}@{EMAIL_DOMAIN}",
        commit=True,
    )
    envelope = Envelope()
    envelope.mail_from = email_address
    envelope.rcpt_tos = [contact.reply_email]
    msg = EmailMessage()
    msg[headers.TO] = contact.reply_email
    msg[headers.SUBJECT] = random_string()
    result = email_handler.handle(envelope, msg)
    assert result == status.E200
    sent_mails = mail_sender.get_stored_emails()
    assert len(sent_mails) == 1
    email_logs = EmailLog.filter_by(user_id=user.id).all()
    assert len(email_logs) == 1
    assert email_logs[0].alias_id == alias.id
    assert email_logs[0].mailbox_id == user.default_mailbox_id


@mail_sender.store_emails_test_decorator
def test_send_email_from_non_canonical_matches_already_existing_user(flask_client):
    email_address = f"{random_string(10)}.suf@gmail.com"
    create_new_user(email=canonicalize_email(email_address))
    user = create_new_user(email=email_address)
    alias = Alias.create_new_random(user)
    Session.commit()
    contact = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email=f"{random_string(10)}@{EMAIL_DOMAIN}",
        commit=True,
    )
    envelope = Envelope()
    envelope.mail_from = email_address
    envelope.rcpt_tos = [contact.reply_email]
    msg = EmailMessage()
    msg[headers.TO] = contact.reply_email
    msg[headers.SUBJECT] = random_string()
    result = email_handler.handle(envelope, msg)
    assert result == status.E200
    sent_mails = mail_sender.get_stored_emails()
    assert len(sent_mails) == 1
    email_logs = EmailLog.filter_by(user_id=user.id).all()
    assert len(email_logs) == 1
    assert email_logs[0].alias_id == alias.id
    assert email_logs[0].mailbox_id == user.default_mailbox_id


@mail_sender.store_emails_test_decorator
def test_break_loop_alias_as_mailbox(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    user.default_mailbox.email = alias.email
    Session.commit()
    envelope = Envelope()
    envelope.mail_from = random_email()
    envelope.rcpt_tos = [alias.email]
    msg = EmailMessage()
    msg[headers.TO] = alias.email
    msg[headers.SUBJECT] = random_string()
    result = email_handler.handle(envelope, msg)
    assert result == status.E525


@mail_sender.store_emails_test_decorator
def test_preserve_headers(flask_client):
    headers_to_keep = [
        headers.SUBJECT,
        headers.DATE,
        headers.MESSAGE_ID,
        headers.REFERENCES,
        headers.IN_REPLY_TO,
        headers.SL_QUEUE_ID,
    ] + headers.MIME_HEADERS
    user = create_new_user()
    alias = Alias.create_new_random(user)
    envelope = Envelope()
    envelope.mail_from = "somewhere@lo.cal"
    envelope.rcpt_tos = [alias.email]
    msg = EmailMessage()
    for header in headers_to_keep:
        msg[header] = header + "keep"
    result = email_handler.handle(envelope, msg)
    assert result == status.E200
    sent_mails = mail_sender.get_stored_emails()
    assert len(sent_mails) == 1
    msg = sent_mails[0].msg
    for header in headers_to_keep:
        assert msg[header] == header + "keep"


def test_not_send_to_pending_to_delete_users(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    user.delete_on = arrow.utcnow()
    envelope = Envelope()
    envelope.mail_from = "somewhere@lo.cal"
    envelope.rcpt_tos = [alias.email]
    msg = EmailMessage()
    result = email_handler.handle(envelope, msg)
    assert result == status.E504


@mail_sender.store_emails_test_decorator
def test_forward_preserves_pgp_key_attachment(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    Session.commit()

    msg = MIMEMultipart("mixed")
    msg[headers.FROM] = "sender@external.com"
    msg[headers.TO] = alias.email
    msg[headers.SUBJECT] = "Signed message with public key"
    msg.attach(MIMEText("Hello, here is my signed message.", "plain"))

    pgp_key = MIMEBase("application", "pgp-keys")
    pgp_key.set_payload(
        b"-----BEGIN PGP PUBLIC KEY BLOCK-----\nfake\n-----END PGP PUBLIC KEY BLOCK-----"
    )
    pgp_key.add_header(
        "Content-Disposition",
        "attachment",
        filename="publickey - sender@external.com.asc",
    )
    msg.attach(pgp_key)

    envelope = Envelope()
    envelope.mail_from = "sender@external.com"
    envelope.rcpt_tos = [alias.email]

    result = email_handler.handle(envelope, msg)
    assert result == status.E200

    sent_mails = mail_sender.get_stored_emails()
    assert len(sent_mails) == 1
    forwarded_msg = sent_mails[0].msg

    # The PGP public key attachment should still be present in the forwarded email
    attachments = [
        part
        for part in forwarded_msg.walk()
        if part.get_content_type() == "application/pgp-keys"
    ]
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "publickey - sender@external.com.asc"


def _create_reply_with_pgp_key_attachment(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    Session.commit()
    contact = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email=f"{random_string(10)}@{EMAIL_DOMAIN}",
        commit=True,
    )

    msg = MIMEMultipart("mixed")
    msg[headers.TO] = contact.reply_email
    msg[headers.SUBJECT] = "Re: signed reply"
    msg.attach(MIMEText("Here is my reply.", "plain"))

    pgp_key = MIMEBase("application", "pgp-keys")
    pgp_key.set_payload(
        b"-----BEGIN PGP PUBLIC KEY BLOCK-----\nfake\n-----END PGP PUBLIC KEY BLOCK-----"
    )
    pgp_key.add_header(
        "Content-Disposition",
        "attachment",
        filename=f"publickey - {user.email}.asc",
    )
    msg.attach(pgp_key)

    envelope = Envelope()
    envelope.mail_from = user.email
    envelope.rcpt_tos = [contact.reply_email]

    return user, msg, envelope


@mail_sender.store_emails_test_decorator
def test_reply_strips_pgp_key_when_config_enabled(flask_client):
    # Verify that when DROP_PGP_KEY_ATTACHMENTS_ON_REPLY is enabled,
    # PGP public key attachments should be removed from replies
    original = config.DROP_PGP_KEY_ATTACHMENTS_ON_REPLY
    config.DROP_PGP_KEY_ATTACHMENTS_ON_REPLY = True
    try:
        _, msg, envelope = _create_reply_with_pgp_key_attachment(flask_client)
        result = email_handler.handle(envelope, msg)
        assert result == status.E200

        sent_mails = mail_sender.get_stored_emails()
        assert len(sent_mails) == 1
        reply_msg = sent_mails[0].msg

        pgp_attachments = [
            part
            for part in reply_msg.walk()
            if part.get_content_type() == "application/pgp-keys"
        ]
        assert len(pgp_attachments) == 0
    finally:
        config.DROP_PGP_KEY_ATTACHMENTS_ON_REPLY = original


@mail_sender.store_emails_test_decorator
def test_reply_preserves_pgp_key_when_config_disabled(flask_client):
    # Verify that when DROP_PGP_KEY_ATTACHMENTS_ON_REPLY is disabled (default),
    # PGP public key attachments should be preserved in replies
    original = config.DROP_PGP_KEY_ATTACHMENTS_ON_REPLY
    config.DROP_PGP_KEY_ATTACHMENTS_ON_REPLY = False
    try:
        user, msg, envelope = _create_reply_with_pgp_key_attachment(flask_client)
        result = email_handler.handle(envelope, msg)
        assert result == status.E200

        sent_mails = mail_sender.get_stored_emails()
        assert len(sent_mails) == 1
        reply_msg = sent_mails[0].msg

        pgp_attachments = [
            part
            for part in reply_msg.walk()
            if part.get_content_type() == "application/pgp-keys"
        ]
        assert len(pgp_attachments) == 1
        assert pgp_attachments[0].get_filename() == f"publickey - {user.email}.asc"
    finally:
        config.DROP_PGP_KEY_ATTACHMENTS_ON_REPLY = original


@mail_sender.store_emails_test_decorator
def test_encoded_word_linebreak_in_from_does_not_inject_header(flask_client):
    """An RFC 2047 encoded word can decode to a string containing a line break.
    It must not end up as an extra header in the message we forward, otherwise
    the sender chooses e.g. the Reply-To the mailbox sees"""
    user = create_new_user()
    alias = Alias.create_new_random(user)
    Session.commit()

    payload = base64.b64encode(b"Evil\nReply-To: attacker@evil.com").decode()
    raw = (
        f"From: =?UTF-8?B?{payload}?= <spammer@gmail.com>\r\n"
        f"To: {alias.email}\r\n"
        "Subject: hello\r\n"
        "Content-Type: text/plain\r\n"
        "\r\n"
        "body\r\n"
    ).encode()
    envelope = Envelope()
    envelope.mail_from = "spammer@gmail.com"
    envelope.rcpt_tos = [alias.email]

    assert email_handler.handle(envelope, message_from_bytes(raw)) == status.E200

    contact = Contact.filter_by(alias_id=alias.id).first()
    assert "\n" not in contact.name
    assert "\r" not in contact.name

    sent_mails = mail_sender.get_stored_emails()
    assert len(sent_mails) == 1
    # serialize and re-parse the way the receiving server does it
    wire = message_to_bytes(sent_mails[0].msg)
    header_block = wire.split(b"\r\n\r\n", 1)[0].decode()
    # the name the sender chose must not start a header line of its own
    assert re.search(r"^Reply-To:", header_block, re.MULTILINE) is None

    forwarded = message_from_bytes(wire)
    assert forwarded.get_all(headers.REPLY_TO) is None
    # the payload may only survive as text inside the headers that legitimately
    # carry the contact name, never as a header of its own
    for header_name, header_value in forwarded.items():
        if header_name not in (headers.FROM, headers.SL_ORIGINAL_FROM):
            assert "attacker@evil.com" not in str(header_value)


def _encoded_word(value: bytes) -> str:
    return f"=?UTF-8?B?{base64.b64encode(value).decode()}?="


@pytest.mark.parametrize(
    "display_name",
    [
        b'"Bob\nX"',
        b'"Evil\nReply-To: attacker@evil.com"',
    ],
)
@mail_sender.store_emails_test_decorator
def test_encoded_word_linebreak_in_to_alias_does_not_break_headers(
    flask_client, display_name
):
    """The alias address in To: is kept as is during the forward phase. A line
    break in its display name must not end up in the headers we forward"""
    user = create_new_user()
    alias = Alias.create_new_random(user)
    Session.commit()

    raw = (
        "From: spammer@gmail.com\r\n"
        f"To: {_encoded_word(display_name)} <{alias.email}>\r\n"
        "Subject: hello\r\n"
        "Content-Type: text/plain\r\n"
        "\r\n"
        "body\r\n"
    ).encode()
    envelope = Envelope()
    envelope.mail_from = "spammer@gmail.com"
    envelope.rcpt_tos = [alias.email]

    assert email_handler.handle(envelope, message_from_bytes(raw)) == status.E200

    sent_mails = mail_sender.get_stored_emails()
    assert len(sent_mails) == 1
    wire = message_to_bytes(sent_mails[0].msg)
    header_block = wire.split(b"\r\n\r\n", 1)[0].decode()
    # every line is either a header or the folded continuation of one
    for line in header_block.split("\r\n"):
        assert re.match(r"^([\w-]+:|[ \t])", line), line
    assert re.search(r"^\s*Reply-To:", header_block, re.MULTILINE) is None

    forwarded = message_from_bytes(wire)
    assert forwarded.get_all(headers.REPLY_TO) is None
    assert alias.email in forwarded[headers.TO]


@pytest.mark.parametrize("header", [headers.TO, headers.CC])
@mail_sender.store_emails_test_decorator
def test_encoded_word_linebreak_in_to_cc_contact_is_sanitized(flask_client, header):
    """Contacts created from To: and Cc: must have their name sanitized"""
    user = create_new_user()
    alias = Alias.create_new_random(user)
    Session.commit()

    display_name = _encoded_word(b'"Bob\rX\nY"')
    raw = (
        "From: spammer@gmail.com\r\n"
        f"To: {alias.email}\r\n"
        f"{header}: {display_name} <cc-victim@gmail.com>\r\n"
        "Subject: hello\r\n"
        "Content-Type: text/plain\r\n"
        "\r\n"
        "body\r\n"
    ).encode()
    envelope = Envelope()
    envelope.mail_from = "spammer@gmail.com"
    envelope.rcpt_tos = [alias.email]

    assert email_handler.handle(envelope, message_from_bytes(raw)) == status.E200

    contact = Contact.get_by(alias_id=alias.id, website_email="cc-victim@gmail.com")
    assert contact is not None
    assert contact.name == "BobX Y"
    assert contact.is_cc == (header == headers.CC)


def _create_matching(user, sl_id: str, original_id: str, with_log: bool = True):
    alias = Alias.create_new_random(user)
    Session.flush()
    email_log_id = None
    if with_log:
        contact = Contact.create(
            user_id=user.id,
            alias_id=alias.id,
            website_email=random_email(),
            reply_email=f"{random_string()}@{EMAIL_DOMAIN}",
            flush=True,
        )
        email_log_id = EmailLog.create(
            user_id=user.id, contact_id=contact.id, alias_id=alias.id, flush=True
        ).id
    MessageIDMatching.create(
        sl_message_id=sl_id,
        original_message_id=original_id,
        email_log_id=email_log_id,
        commit=True,
    )
    return alias


def _msg_with_ids(sl_id: str, other_id: str) -> EmailMessage:
    msg = EmailMessage()
    msg[headers.IN_REPLY_TO] = sl_id
    msg[headers.REFERENCES] = f"<before@x.com> {sl_id} {other_id}"
    return msg


def test_replace_sl_message_id_only_for_owner(flask_client):
    user_a = create_new_user()
    user_b = create_new_user()
    sl_id = f"<{random_string()}@{EMAIL_DOMAIN}>"
    original_id = f"<{random_string()}@victim.example>"
    other_id = "<other@x.com>"
    _create_matching(user_a, sl_id, original_id)
    # legacy row without email log is never mapped
    null_sl_id = f"<{random_string()}@{EMAIL_DOMAIN}>"
    null_original = f"<{random_string()}@legacy.example>"
    _create_matching(user_a, null_sl_id, null_original, with_log=False)

    msg_a = _msg_with_ids(sl_id, other_id)
    email_handler.replace_sl_message_id_by_original_message_id(msg_a, user_a)
    assert msg_a[headers.IN_REPLY_TO] == original_id
    assert msg_a[headers.REFERENCES] == f"<before@x.com> {original_id} {other_id}"

    msg_b = _msg_with_ids(sl_id, other_id)
    email_handler.replace_sl_message_id_by_original_message_id(msg_b, user_b)
    assert msg_b[headers.IN_REPLY_TO] == sl_id
    assert msg_b[headers.REFERENCES] == f"<before@x.com> {sl_id} {other_id}"

    msg_null = _msg_with_ids(null_sl_id, other_id)
    email_handler.replace_sl_message_id_by_original_message_id(msg_null, user_a)
    assert msg_null[headers.IN_REPLY_TO] == null_sl_id
    assert null_original not in str(msg_null[headers.REFERENCES])


@mail_sender.store_emails_test_decorator
def test_forward_does_not_unmask_other_user_message_id(flask_client):
    user_a = create_new_user()
    user_b = create_new_user()
    alias_b = Alias.create_new_random(user_b)
    sl_id = f"<{random_string()}@{EMAIL_DOMAIN}>"
    original_id = f"<{random_string()}@victim.example>"
    _create_matching(user_a, sl_id, original_id)

    msg = load_eml_file("reference_encoded.eml", {"alias_email": alias_b.email})
    del msg[headers.IN_REPLY_TO]
    del msg[headers.REFERENCES]
    msg[headers.IN_REPLY_TO] = sl_id
    msg[headers.REFERENCES] = sl_id
    envelope = Envelope()
    envelope.mail_from = "somewhere@rainbow.com"
    envelope.rcpt_tos = [alias_b.email]
    assert email_handler.handle(envelope, msg) == status.E200

    sent = mail_sender.get_stored_emails()
    assert len(sent) == 1
    assert sent[0].msg[headers.IN_REPLY_TO] == sl_id
    assert sl_id in str(sent[0].msg[headers.REFERENCES])
    assert original_id not in sent[0].msg.as_string()


@mail_sender.store_emails_test_decorator
def test_reply_replaces_original_message_ids_in_thread_headers(flask_client):
    user = create_new_user()
    sl_id = f"<{random_string()}@{EMAIL_DOMAIN}>"
    original_id = f"<{random_string()}@mailbox.example>"
    other_id = "<other@x.com>"
    alias = _create_matching(user, sl_id, original_id)
    contact = Contact.create(
        user_id=user.id,
        alias_id=alias.id,
        website_email=random_email(),
        reply_email=f"{random_string()}@{EMAIL_DOMAIN}",
        commit=True,
    )
    msg = EmailMessage()
    msg[headers.TO] = contact.reply_email
    msg[headers.SUBJECT] = random_string()
    msg[headers.IN_REPLY_TO] = f"{other_id} {original_id}"
    msg[headers.REFERENCES] = f"{other_id} {original_id}"
    envelope = Envelope()
    envelope.mail_from = alias.mailbox.email
    envelope.rcpt_tos = [contact.reply_email]
    assert email_handler.handle(envelope, msg) == status.E200

    sent = mail_sender.get_stored_emails()
    assert len(sent) == 1
    assert sent[0].msg[headers.IN_REPLY_TO] == f"{other_id} {sl_id}"
    assert sent[0].msg[headers.REFERENCES] == f"{other_id} {sl_id}"


@mail_sender.store_emails_test_decorator
def test_reply_does_not_use_other_user_sl_message_id(flask_client):
    user_a = create_new_user()
    user_b = create_new_user()
    sl_id = f"<{random_string()}@{EMAIL_DOMAIN}>"
    original_id = f"<{random_string()}@victim.example>"
    _create_matching(user_a, sl_id, original_id)

    alias_b = Alias.create_new_random(user_b)
    Session.flush()
    contact_b = Contact.create(
        user_id=user_b.id,
        alias_id=alias_b.id,
        website_email=random_email(),
        reply_email=f"{random_string()}@{EMAIL_DOMAIN}",
        commit=True,
    )
    msg = EmailMessage()
    msg[headers.TO] = contact_b.reply_email
    msg[headers.SUBJECT] = random_string()
    msg[headers.IN_REPLY_TO] = original_id
    msg[headers.REFERENCES] = original_id
    envelope = Envelope()
    envelope.mail_from = alias_b.mailbox.email
    envelope.rcpt_tos = [contact_b.reply_email]
    assert email_handler.handle(envelope, msg) == status.E200

    sent = mail_sender.get_stored_emails()
    assert len(sent) == 1
    assert sent[0].msg[headers.IN_REPLY_TO] == original_id
    assert sent[0].msg[headers.REFERENCES] == original_id
    assert sl_id not in sent[0].msg.as_string()


@mail_sender.store_emails_test_decorator
def test_forward_restores_in_reply_to_with_comment(flask_client):
    user = create_new_user()
    sl_id = f"<{random_string()}@{EMAIL_DOMAIN}>"
    original_id = f"<{random_string()}@mailbox.example>"
    alias = _create_matching(user, sl_id, original_id)
    sender = random_email()
    msg = EmailMessage()
    msg[headers.FROM] = sender
    msg[headers.TO] = alias.email
    msg[headers.SUBJECT] = random_string()
    msg[headers.IN_REPLY_TO] = f"{sl_id} (sent by the alias)"
    envelope = Envelope()
    envelope.mail_from = sender
    envelope.rcpt_tos = [alias.email]
    assert email_handler.handle(envelope, msg) == status.E200

    sent = mail_sender.get_stored_emails()
    assert len(sent) == 1
    assert sent[0].msg[headers.IN_REPLY_TO] == f"{original_id} (sent by the alias)"


def test_forward_unexpected_send_error_drops_email_log(flask_client, monkeypatch):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    Session.commit()
    alias_id = alias.id

    def failing_sendmail(*args, **kwargs):
        raise ConnectionResetError("connection reset by peer")

    monkeypatch.setattr(email_handler, "sl_sendmail", failing_sendmail)

    msg = EmailMessage()
    msg[headers.FROM] = "somewhere@rainbow.com"
    msg[headers.TO] = alias.email
    msg[headers.SUBJECT] = random_string()
    envelope = Envelope()
    envelope.mail_from = "somewhere@rainbow.com"
    envelope.rcpt_tos = [alias.email]

    # handle_DATA answers 421 for unexpected errors, so Postfix retries: the
    # failed attempt must not leave an EmailLog behind or the retry duplicates it
    with pytest.raises(ConnectionResetError):
        email_handler.handle(envelope, msg)

    Session.rollback()
    assert EmailLog.filter_by(alias_id=alias_id).count() == 0


@pytest.mark.parametrize(
    "mailbox_email, sender, authorized, loop",
    [
        ("{r}test@proton.me", "{r}test@proton.me", None, True),
        ("{r}test@proton.me", "{r}.test@proton.me", None, True),
        ("{r}.test@proton.me", "{r}test@proton.me", None, True),
        ("{r}test@proton.me", "{r}test+tag@proton.me", None, True),
        ("{r}test@gmail.com", "{r}test@googlemail.com", None, True),
        ("other{r}@example.com", "{r}.test@proton.me", "{r}test@proton.me", True),
        ("{r}test@proton.me", "{r}test@pm.me", None, False),
        ("{r}test@proton.me", "unrelated{r}@example.com", None, False),
        ("{r}b@example.com", "{r0}.{r1}b@example.com", None, False),
        ("{r}test@proton.me", "", None, False),
    ],
)
@mail_sender.store_emails_test_decorator
def test_handle_forward_loop_detection_uses_equivalent_addresses(
    flask_client, mailbox_email, sender, authorized, loop
):
    r = random_string(8).lower()
    fmt = lambda v: v.format(r=r, r0=r[0], r1=r[1:]) if v else v  # noqa: E731
    user = create_new_user()
    alias = Alias.create_new_random(user)
    mailbox = user.default_mailbox
    mailbox.email = fmt(mailbox_email)
    mailbox.verified = True
    if authorized:
        AuthorizedAddress.create(
            user_id=user.id, mailbox_id=mailbox.id, email=fmt(authorized)
        )
    Session.commit()
    envelope = Envelope()
    envelope.mail_from = fmt(sender)
    envelope.rcpt_tos = [alias.email]
    msg = EmailMessage()
    msg[headers.FROM] = "someone@example.org"
    msg[headers.TO] = alias.email
    msg[headers.SUBJECT] = subject = random_string()

    result = email_handler.handle_forward(envelope, msg, alias.email)

    forwarded = [
        m for m in mail_sender.get_stored_emails() if m.msg[headers.SUBJECT] == subject
    ]
    if loop:
        assert result == [(True, status.E209)]
        assert forwarded == []
    else:
        assert result != [(True, status.E209)]
        assert len(forwarded) == 1


@mail_sender.store_emails_test_decorator
def test_handle_forward_matching_from_header_does_not_trigger_loop(flask_client):
    user = create_new_user()
    alias = Alias.create_new_random(user)
    envelope = Envelope()
    envelope.mail_from = random_email()
    envelope.rcpt_tos = [alias.email]
    msg = EmailMessage()
    msg[headers.FROM] = user.default_mailbox.email
    msg[headers.TO] = alias.email
    msg[headers.SUBJECT] = random_string()
    result = email_handler.handle_forward(envelope, msg, alias.email)
    assert result != [(True, status.E209)]
