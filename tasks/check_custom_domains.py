import arrow
from sqlalchemy.orm.exc import ObjectDeletedError

from app import config
from app.custom_domain_validation import CustomDomainValidation, is_mx_equivalent
from app.db import Session
from app.dns_utils import get_mx_domains, DNSLookupError
from app.email_utils import send_email_with_rate_control, render
from app.log import LOG
from app.models import CustomDomain, Alias
from app.user_audit_log_utils import emit_user_audit_log, UserAuditLogAction

UNVERIFIED_DOMAIN_EXPIRY_DAYS = 5
AUDIT_LOG_SOURCE = "periodic custom domain DNS check task"


def check_all_custom_domains():
    # Delete custom domains that haven't been verified in a few days
    for custom_domain in (
        CustomDomain.filter(
            CustomDomain.verified == False,  # noqa: E712
            CustomDomain.created_at
            < arrow.now().shift(days=-UNVERIFIED_DOMAIN_EXPIRY_DAYS),
        )
        .enable_eagerloads(False)
        .yield_per(100)
    ):
        alias_count = Alias.filter(Alias.custom_domain_id == custom_domain.id).count()
        if alias_count > 0:
            LOG.warning(
                f"Custom Domain {custom_domain} has {alias_count} aliases. Won't delete"
            )
        else:
            LOG.i(f"Deleting unverified old custom domain {custom_domain}")
            user = custom_domain.user
            domain_id = custom_domain.id
            domain_name = custom_domain.domain
            CustomDomain.delete(domain_id)
            emit_user_audit_log(
                user=user,
                action=UserAuditLogAction.DeleteCustomDomain,
                message=f"Custom domain {domain_id} ({domain_name}) deleted by the {AUDIT_LOG_SOURCE}: "
                f"not verified within {UNVERIFIED_DOMAIN_EXPIRY_DAYS} days of creation",
            )
    # Commit the deletions now: the loop below calls Session.close() which would
    # otherwise roll them back unless a domain check happened to commit first.
    Session.commit()

    LOG.d("Check verified domain for DNS issues")

    last_custom_domain_id = 0
    while True:
        custom_domains = (
            CustomDomain.filter(
                CustomDomain.verified == True,  # noqa: E712
                CustomDomain.id > last_custom_domain_id,
            )
            .order_by(CustomDomain.id.asc())
            .limit(100)
            .all()
        )
        if len(custom_domains) == 0:
            break
        for custom_domain in custom_domains:
            last_custom_domain_id = max(last_custom_domain_id, custom_domain.id)
            try:
                check_single_custom_domain(custom_domain)
            except ObjectDeletedError:
                LOG.i("custom domain has been deleted")
        # This may be a long running process. Refetch a conn periodically
        Session.close()


def check_single_custom_domain(custom_domain: CustomDomain):
    if custom_domain.user.disabled:
        return
    try:
        mx_domains = get_mx_domains(custom_domain.domain, raise_on_error=True)
    except DNSLookupError as e:
        # The DNS query itself failed (timeout, SERVFAIL, broken nameserver...). That doesn't
        # mean the records are wrong, so don't count it as a failed check
        LOG.w(
            f"Could not check MX records for domain {custom_domain} of user {custom_domain.user}: {e}. Skipping"
        )
        return
    validator = CustomDomainValidation(
        dkim_domain=config.EMAIL_DOMAIN,
        partner_domains=config.PARTNER_DNS_CUSTOM_DOMAINS,
        partner_domains_validation_prefixes=config.PARTNER_CUSTOM_DOMAIN_VALIDATION_PREFIXES,
    )
    expected_custom_domains = validator.get_expected_mx_records(custom_domain)
    if not is_mx_equivalent(mx_domains, expected_custom_domains):
        user = custom_domain.user
        LOG.w(
            f"The MX record is not correctly set for domain {custom_domain} of user {user}. Got {mx_domains}. Retried {custom_domain.nb_failed_checks} days",
        )

        if (
            not custom_domain.updated_at
            or custom_domain.updated_at <= arrow.now().shift(days=-1)
        ):
            # Only update it once a day
            custom_domain.nb_failed_checks += 1

        # send alert if fail for MAX_DOMAIN_CHECKS consecutive days
        if custom_domain.nb_failed_checks > config.MAX_DOMAIN_CHECKS:
            domain_dns_url = f"{config.URL}/dashboard/domains/{custom_domain.id}/dns"
            LOG.w("Alert domain MX check fails %s about %s", user, custom_domain)
            send_email_with_rate_control(
                user,
                config.AlERT_WRONG_MX_RECORD_CUSTOM_DOMAIN,
                user.email,
                f"Please update {custom_domain.domain} DNS on SimpleLogin",
                render(
                    "transactional/custom-domain-dns-issue.txt.jinja2",
                    user=user,
                    custom_domain=custom_domain,
                    domain_dns_url=domain_dns_url,
                ),
                max_nb_alert=1,
                nb_day=30,
                retries=3,
            )
            LOG.w(
                "De-verifying domain %s after %d failed MX checks",
                custom_domain,
                custom_domain.nb_failed_checks,
            )
            emit_user_audit_log(
                user=user,
                action=UserAuditLogAction.UpdateCustomDomain,
                message=f"Custom domain {custom_domain.id} ({custom_domain.domain}) deactivated by the {AUDIT_LOG_SOURCE}: "
                f"MX records not correctly set up after {custom_domain.nb_failed_checks} failed checks. "
                f"Got {mx_domains}, expected {expected_custom_domains}",
            )
            # reset domain
            custom_domain.verified = False
            custom_domain.dkim_verified = False
            custom_domain.dmarc_verified = False
            custom_domain.spf_verified = False
            custom_domain.nb_failed_checks = 0
    else:
        # reset checks
        custom_domain.nb_failed_checks = 0
    Session.commit()
