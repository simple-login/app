import monitoring
import pgpy
import pytest
from datetime import timedelta
from pgpy.constants import (
    HashAlgorithm,
    KeyFlags,
    PubKeyAlgorithm,
    SignatureType,
    SymmetricKeyAlgorithm,
)

from app import config, metrics
from tests.metrics.utils import GaugeRecordingBackend
from monitoring import _process_ps_output


def test_monitoring_proc_count():
    data = """
    PID TTY      STAT   TIME COMMAND
   1432 ?        S<     0:00 [loop44]
   3438 ?        Ssl    0:00 /bin/sh arg
   3440 ?        Sl     0:00 /bin/cron args
   3440 ?        Sl     0:00 smtp arg
   3448 ?        Sl     0:00 smtpd arg
   3441 ?        Sl     0:00 other smtpd arg
    """
    result = _process_ps_output(["smtp", "smtpd", "cron"], data)
    assert 1 == result["smtp"]
    assert 1 == result["smtpd"]
    assert 0 == result["cron"]


@pytest.fixture(autouse=True)
def _reset_expiry_cache():
    monitoring._signer_key_expiration.cache_clear()
    yield
    monitoring._signer_key_expiration.cache_clear()


def _armored_key(expires_in: timedelta | None) -> str:
    key = pgpy.PGPKey.new(PubKeyAlgorithm.RSAEncryptOrSign, 2048)
    key.add_uid(
        pgpy.PGPUID.new("test"),
        usage={KeyFlags.Sign},
        hashes=[HashAlgorithm.SHA256],
        ciphers=[SymmetricKeyAlgorithm.AES256],
        key_expiration=expires_in,
    )
    return str(key)


def test_signer_key_expiry_gauge(monkeypatch):
    monkeypatch.setattr(
        config, "PGP_SENDER_PRIVATE_KEY", _armored_key(timedelta(days=10))
    )
    backend = GaugeRecordingBackend()
    metrics.configure([backend])

    monitoring.log_pgp_signer_key_expiration()

    ((name, value),) = backend.gauges
    assert name == "Custom/pgp_sender_key_seconds_until_expiry"
    assert timedelta(days=9, hours=23) < timedelta(seconds=value) <= timedelta(days=10)


def test_signer_key_parsed_once(monkeypatch):
    monkeypatch.setattr(
        config, "PGP_SENDER_PRIVATE_KEY", _armored_key(timedelta(days=1))
    )
    metrics.configure([GaugeRecordingBackend()])

    first = monitoring._signer_key_expiration()
    monkeypatch.setattr(config, "PGP_SENDER_PRIVATE_KEY", None)
    assert monitoring._signer_key_expiration() is first


def test_signer_key_without_expiry_emits_nothing(monkeypatch):
    monkeypatch.setattr(config, "PGP_SENDER_PRIVATE_KEY", _armored_key(None))
    backend = GaugeRecordingBackend()
    metrics.configure([backend])

    monitoring.log_pgp_signer_key_expiration()

    assert backend.gauges == [] and backend.metrics == []


def test_no_signer_key_emits_nothing(monkeypatch):
    monkeypatch.setattr(config, "PGP_SENDER_PRIVATE_KEY", None)
    backend = GaugeRecordingBackend()
    metrics.configure([backend])

    monitoring.log_pgp_signer_key_expiration()

    assert backend.gauges == []


def test_unparsable_signer_key_does_not_raise(monkeypatch):
    monkeypatch.setattr(config, "PGP_SENDER_PRIVATE_KEY", "garbage")
    backend = GaugeRecordingBackend()
    metrics.configure([backend])

    monitoring.log_pgp_signer_key_expiration()
    monitoring.log_pgp_signer_key_expiration()

    assert backend.gauges == []


def _key_with_subkey(
    primary_expiry: timedelta | None,
    sub_usage: set[KeyFlags],
    sub_expiry: timedelta | None,
) -> str:
    key = pgpy.PGPKey.new(PubKeyAlgorithm.RSAEncryptOrSign, 2048)
    key.add_uid(
        pgpy.PGPUID.new("test"),
        usage={KeyFlags.Sign},
        hashes=[HashAlgorithm.SHA256],
        ciphers=[SymmetricKeyAlgorithm.AES256],
        key_expiration=primary_expiry,
    )
    sub = pgpy.PGPKey.new(PubKeyAlgorithm.RSAEncryptOrSign, 2048)
    if sub_expiry is None:
        key.add_subkey(sub, usage=sub_usage)
        return str(key)

    # pgpy 0.5.4 ignores ``key_expiration`` on subkey bindings, so inject the
    # KeyExpirationTime subpacket into the binding signature before it is signed.
    original_new = pgpy.PGPSignature.new

    def new_with_expiry(sig_type, *args, **kwargs):  # type: ignore[no-untyped-def]
        sig = original_new(sig_type, *args, **kwargs)
        if sig_type == SignatureType.Subkey_Binding:
            sig._signature.subpackets.addnew(
                "KeyExpirationTime", hashed=True, expires=sub_expiry
            )
        return sig

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pgpy.PGPSignature, "new", staticmethod(new_with_expiry))
        key.add_subkey(sub, usage=sub_usage)
    return str(key)


def test_encryption_subkey_is_ignored(monkeypatch):
    armored = _key_with_subkey(
        timedelta(days=10), {KeyFlags.EncryptCommunications}, timedelta(days=2)
    )
    monkeypatch.setattr(config, "PGP_SENDER_PRIVATE_KEY", armored)
    backend = GaugeRecordingBackend()
    metrics.configure([backend])

    monitoring.log_pgp_signer_key_expiration()

    ((_, value),) = backend.gauges
    assert timedelta(days=9, hours=23) < timedelta(seconds=value) <= timedelta(days=10)


def test_signing_subkey_expiring_first_wins(monkeypatch):
    armored = _key_with_subkey(timedelta(days=10), {KeyFlags.Sign}, timedelta(days=2))
    monkeypatch.setattr(config, "PGP_SENDER_PRIVATE_KEY", armored)
    backend = GaugeRecordingBackend()
    metrics.configure([backend])

    monitoring.log_pgp_signer_key_expiration()

    ((_, value),) = backend.gauges
    assert timedelta(days=1, hours=23) < timedelta(seconds=value) <= timedelta(days=2)


_ALL_MONITOR_FLAGS = (
    "MONITOR_POSTFIX",
    "MONITOR_DB_CONNECTIONS",
    "MONITOR_SYNC_EVENTS",
    "MONITOR_JOBS",
    "MONITOR_PGP_SIGNER_KEY",
)


def test_all_collectors_enabled_by_default():
    for flag in _ALL_MONITOR_FLAGS:
        assert getattr(config, flag) is True
    assert config.MONITOR_UPCLOUD_DB is False
    assert len(monitoring.enabled_collectors()) == 9


def test_disabled_monitor_groups_are_skipped(monkeypatch):
    monkeypatch.setattr(config, "MONITOR_POSTFIX", False)
    monkeypatch.setattr(config, "MONITOR_SYNC_EVENTS", False)

    collectors = monitoring.enabled_collectors()

    assert monitoring.log_postfix_metrics not in collectors
    assert monitoring.log_pending_to_process_events not in collectors
    assert monitoring.log_events_pending_dead_letter not in collectors
    assert monitoring.log_failed_events not in collectors
    assert monitoring.log_nb_db_connection in collectors
    assert monitoring.log_failed_jobs in collectors
    assert monitoring.log_pgp_signer_key_expiration in collectors


def test_everything_disabled(monkeypatch):
    for flag in _ALL_MONITOR_FLAGS:
        monkeypatch.setattr(config, flag, False)

    assert monitoring.enabled_collectors() == []


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, True),
        ("", True),
        ("true", True),
        ("1", True),
        (" YES ", True),
        ("on", True),
        ("false", False),
        ("0", False),
        ("No", False),
        ("off", False),
    ],
)
def test_get_env_bool(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("SL_TEST_BOOL", raising=False)
    else:
        monkeypatch.setenv("SL_TEST_BOOL", raw)

    assert config.get_env_bool("SL_TEST_BOOL", True) is expected


def test_get_env_bool_rejects_typos(monkeypatch):
    monkeypatch.setenv("SL_TEST_BOOL", "flase")

    with pytest.raises(ValueError, match="SL_TEST_BOOL"):
        config.get_env_bool("SL_TEST_BOOL", True)
