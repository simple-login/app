import configparser
import functools
import os
import subprocess
from datetime import datetime, timezone
from time import sleep
from typing import Callable, Dict, List

import arrow
from sl_pgp import PgpException, parse_key
from sqlalchemy import text

from app import config, metrics
from app.models import JobState
from app.config import JOB_MAX_ATTEMPTS, JOB_TAKEN_RETRY_WAIT_MINS
from app.db import Session
from app.log import LOG
from app.metrics_server import start_metrics_server_from_config
from job_runner import get_jobs_to_run_query
from monitor.metric_exporter import MetricExporter

# the number of consecutive fails
# if more than _max_nb_fails, alert
# reset whenever the system comes back to normal
# a system is considered fail if incoming_queue + active_queue > 50
_nb_failed = 0

_max_nb_fails = 10

# the maximum number of emails in incoming & active queue
_max_incoming = 50

_NR_CONFIG_FILE_LOCATION_VAR = "NEW_RELIC_CONFIG_FILE"


def get_newrelic_license() -> str:
    nr_file = os.environ.get(_NR_CONFIG_FILE_LOCATION_VAR, None)
    if nr_file is None:
        raise Exception(f"{_NR_CONFIG_FILE_LOCATION_VAR} not defined")

    parser = configparser.ConfigParser()
    parser.read(nr_file)
    return parser["newrelic"]["license_key"]


_PGP_KEY_EXPIRY_METRIC = "Custom/pgp_sender_key_seconds_until_expiry"


@functools.cache
def _signer_key_expiration() -> datetime | None:
    """Return when the PGP sender key stops being usable for signing.

    The key is fixed for the life of the process, so it is parsed once and the
    outcome cached, failures included: later ticks neither re-parse nor repeat
    the log line. The earliest of the primary key expiry and the latest expiry
    among signing subkeys is used. ``None`` means "nothing to report": no key
    configured, a key that never expires, or an unparsable key.
    """
    armored = config.PGP_SENDER_PRIVATE_KEY
    if not armored:
        LOG.d("No PGP_SENDER_PRIVATE_KEY configured, no expiry gauge")
        return None

    try:
        info = parse_key(armored)
        candidates: list[int | None] = [info.expiration_time]
        signing_subkeys = [s for s in info.subkeys if s.capabilities.can_sign]
        if signing_subkeys:
            # Signing works as long as one signing subkey is valid.
            subkey_expiries = [s.expiration_time for s in signing_subkeys]
            candidates.append(None if None in subkey_expiries else max(subkey_expiries))
        expiries = [e for e in candidates if e is not None]
    except PgpException as e:
        LOG.e(f"Could not read the expiry of the PGP sender key: {e!r}")
        return None

    if not expiries:
        LOG.i("PGP sender key never expires, no expiry gauge")
        return None

    return datetime.fromtimestamp(min(expiries), tz=timezone.utc)


@metrics.background_task
def log_pgp_signer_key_expiration() -> None:
    """Publish the seconds left before the PGP sender key expires.

    Negative once expired. Never raises: the monitoring loop must survive.
    """
    try:
        expires_at = _signer_key_expiration()
        if expires_at is None:
            return
        seconds_left = (expires_at - datetime.now(timezone.utc)).total_seconds()
        metrics.set_gauge(_PGP_KEY_EXPIRY_METRIC, seconds_left)
    except Exception as e:
        LOG.e(f"Could not publish the PGP sender key expiry gauge: {e!r}")


@metrics.background_task
def log_postfix_metrics():
    """Look at different metrics and alert appropriately"""
    incoming_queue = nb_files("/var/spool/postfix/incoming")
    active_queue = nb_files("/var/spool/postfix/active")
    deferred_queue = nb_files("/var/spool/postfix/deferred")
    LOG.d("postfix queue sizes %s %s %s", incoming_queue, active_queue, deferred_queue)

    metrics.record_metric("Custom/postfix_incoming_queue", incoming_queue)
    metrics.record_metric("Custom/postfix_active_queue", active_queue)
    metrics.record_metric("Custom/postfix_deferred_queue", deferred_queue)

    proc_counts = get_num_procs(["smtp", "smtpd", "bounce", "cleanup"])
    for proc_name in proc_counts:
        LOG.d(f"Process count {proc_counts}")
        metrics.record_metric(
            f"Custom/process_{proc_name}_count", proc_counts[proc_name]
        )


def nb_files(directory) -> int:
    """return the number of files in directory and its subdirectories"""
    return sum(len(files) for _, _, files in os.walk(directory))


def get_num_procs(proc_names: List[str]) -> Dict[str, int]:
    data = (
        subprocess.Popen(["ps", "ax"], stdout=subprocess.PIPE)
        .communicate()[0]
        .decode("utf-8")
    )
    return _process_ps_output(proc_names, data)


def _process_ps_output(proc_names: List[str], data: str) -> Dict[str, int]:
    proc_counts = {proc_name: 0 for proc_name in proc_names}
    lines = data.split("\n")
    for line in lines:
        entry = [field for field in line.strip().split() if field.strip()]
        if len(entry) < 5:
            continue
        if entry[4][0] == "[":
            continue
        for proc_name in proc_names:
            if entry[4] == proc_name:
                proc_counts[proc_name] += 1
    return proc_counts


@metrics.background_task
def log_nb_db_connection():
    # get the number of connections to the DB
    r = Session.execute(text("select count(*) from pg_stat_activity;"))
    nb_connection = list(r)[0][0]

    LOG.d("number of db connections %s", nb_connection)
    metrics.record_metric("Custom/nb_db_connections", nb_connection)


@metrics.background_task
def log_nb_db_connection_by_app_name():
    # get the number of connections to the DB
    rows = Session.execute(
        text(
            "SELECT application_name, count(datid) FROM pg_stat_activity group by application_name"
        )
    )
    for row in rows:
        if row[0].find("sl-") == 0:
            LOG.d("number of db connections for app %s = %s", row[0], row[1])
            metrics.record_metric(f"Custom/nb_db_app_connection/{row[0]}", row[1])


@metrics.background_task
def log_pending_to_process_events():
    r = Session.execute(
        text("select count(*) from sync_event WHERE taken_time IS NULL;")
    )
    events_pending = list(r)[0][0]

    LOG.d("number of events pending to process %s", events_pending)
    metrics.record_metric("Custom/sync_events_pending_to_process", events_pending)


@metrics.background_task
def log_events_pending_dead_letter():
    since = arrow.now().shift(minutes=-10).datetime
    r = Session.execute(
        text(
            """
        SELECT COUNT(*)
        FROM sync_event
        WHERE (taken_time IS NOT NULL AND taken_time < :since)
           OR (taken_time IS NULL AND created_at < :since)
        """
        ),
        {"since": since},
    )
    events_pending = list(r)[0][0]

    LOG.d("number of events pending dead letter %s", events_pending)
    metrics.record_metric("Custom/sync_events_pending_dead_letter", events_pending)


@metrics.background_task
def log_failed_events():
    r = Session.execute(
        text(
            """
        SELECT COUNT(*)
        FROM sync_event
        WHERE retry_count >= 10;
        """
        )
    )
    failed_events = list(r)[0][0]

    LOG.d("number of failed events %s", failed_events)
    metrics.record_metric("Custom/sync_events_failed", failed_events)


@metrics.background_task
def log_jobs_to_run():
    taken_before_time = arrow.now().shift(minutes=-JOB_TAKEN_RETRY_WAIT_MINS)
    query = get_jobs_to_run_query(taken_before_time)
    count = query.count()
    LOG.d(f"Pending jobs to run: {count}")
    metrics.record_metric("Custom/jobs_to_run", count)


@metrics.background_task
def log_failed_jobs():
    r = Session.execute(
        text(
            """
        SELECT COUNT(*)
        FROM job
        WHERE (
            state = :error_state
            OR (state = :taken_state AND attempts >= :max_attempts)
        )
        """
        ),
        {
            "error_state": JobState.error.value,
            "taken_state": JobState.taken.value,
            "max_attempts": JOB_MAX_ATTEMPTS,
        },
    )
    failed_jobs = list(r)[0][0]

    LOG.d(f"Failed jobs: {failed_jobs}")
    metrics.record_metric("Custom/failed_jobs", failed_jobs)


def enabled_collectors() -> list[Callable[[], None]]:
    """Collectors to run each tick, filtered by the MONITOR_* config flags."""
    groups: list[tuple[bool, list[Callable[[], None]]]] = [
        (config.MONITOR_POSTFIX, [log_postfix_metrics]),
        (
            config.MONITOR_DB_CONNECTIONS,
            [log_nb_db_connection, log_nb_db_connection_by_app_name],
        ),
        (
            config.MONITOR_SYNC_EVENTS,
            [
                log_pending_to_process_events,
                log_events_pending_dead_letter,
                log_failed_events,
            ],
        ),
        (config.MONITOR_JOBS, [log_jobs_to_run, log_failed_jobs]),
        (config.MONITOR_PGP_SIGNER_KEY, [log_pgp_signer_key_expiration]),
    ]
    return [fn for enabled, fns in groups if enabled for fn in fns]


if __name__ == "__main__":
    collectors = enabled_collectors()
    # Only build the exporter when needed: it requires the Upcloud credentials
    # and the New Relic config file, and raises at startup without them.
    exporter = (
        MetricExporter(get_newrelic_license()) if config.MONITOR_UPCLOUD_DB else None
    )
    LOG.i(
        "Monitoring enabled for: %s%s",
        [fn.__name__ for fn in collectors],
        " + upcloud db" if exporter else "",
    )
    start_metrics_server_from_config("monitoring")
    while True:
        for collector in collectors:
            collector()
        Session.close()

        if exporter is not None:
            exporter.run()

        # 1 min
        sleep(60)
