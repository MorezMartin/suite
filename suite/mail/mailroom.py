"""Client for Mailroom, the app that runs the mail servers.

A site whose Suite Tenant has a Mail Tenant talks to Mailroom directly. Suite Cloud keeps the
credentials and hands them over when the site asks (``tenant.get_mail_settings``): the Mail
Tenant's id and secret, Mailroom's URL, and the mail server's URL. Every directory change then
goes to Mailroom's tenant API with ``Authorization: Tenant <id>:<secret>`` — accounts, passwords,
aliases, groups, domains — as Mailroom's ``docs/api/README.md`` describes. A site whose tenant
has no such secret keeps going through Suite Cloud, as it did before.

This module is a thin shim: one function per call the mail directory makes, and Mailroom's
answer handed back unchanged.
"""

import json
from contextlib import suppress
from typing import Any

import frappe
import requests
from frappe import _

API = "/api/v2/method/mailroom.api."
TIMEOUT = (10, 30)  # seconds to connect, and to wait for data

# Mailroom's contract: the verb follows the method name, and everything else is a POST (a
# ``create_``, or an action such as ``rotate_app_password``).
VERB_BY_PREFIX = {
    "list_": "GET",
    "get_": "GET",
    "check_": "GET",
    "ping": "GET",
    "update_": "PATCH",
    "set_": "PUT",
    "delete_": "DELETE",
    "remove_": "DELETE",
}

# Mailroom names the exception it raised; the site re-raises the matching Frappe class, so a
# caller tells a duplicate from a refusal from a missing object, exactly as it does for Suite
# Cloud (suite/mail/suite_cloud/__init__.py).
_EXCEPTIONS_BY_TYPE = {
    "DoesNotExistError": frappe.DoesNotExistError,
    "DuplicateEntryError": frappe.DuplicateEntryError,
    "TooManyRequestsError": frappe.TooManyRequestsError,
    "ValidationError": frappe.ValidationError,
    "InvalidInputError": frappe.ValidationError,
    "MailNotConfiguredError": frappe.ValidationError,
    "ClusterRejectedError": frappe.ValidationError,
    "AuthenticationError": frappe.PermissionError,
    "TenantAuthError": frappe.PermissionError,
    "PermissionError": frappe.PermissionError,
    "TenantSuspendedError": frappe.PermissionError,
    "TenantAddressError": frappe.PermissionError,
    "SendLimitsNotAllowedError": frappe.PermissionError,
}

# Without a type, the status code decides.
_EXCEPTIONS_BY_STATUS = {
    401: frappe.PermissionError,
    403: frappe.PermissionError,
    404: frappe.DoesNotExistError,
    409: frappe.DuplicateEntryError,
    429: frappe.TooManyRequestsError,
}

# Where the credentials a site was given are kept for the request; False once asked and absent.
_SETTINGS_ATTR = "mailroom_mail_settings"


class MailroomClient:
    """The tenant API of one Mailroom, as one Mail Tenant."""

    def __init__(
        self, base_url: str, tenant: str, secret: str, verify_ssl: bool = True, timeout=TIMEOUT
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = verify_ssl
        self.session.headers.update(
            {
                "Authorization": f"Tenant {tenant}:{secret}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

    def call(self, method: str, **params: Any) -> Any:
        """Calls ``mailroom.api.<method>`` and returns its data.

        ``method`` names the API and the call: ``mail.accounts.create_account`` and friends for
        the mail directory. Refusals come back as the Frappe exception Mailroom raised; anything
        that is not a refusal is logged and reported as Mailroom being unavailable.
        """

        url = f"{self.base_url}{API}{method}"
        verb, payload = encoded(verb_for(method), {k: v for k, v in params.items() if v is not None})
        try:
            # No redirects: the tenant's secret must not follow a Location header to another host.
            response = self.session.request(verb, url, timeout=self.timeout, allow_redirects=False, **payload)
        except requests.RequestException as e:
            _throw_unavailable(f"Mailroom unreachable ({method})", str(e))

        if response.ok:
            body = response.json() if response.content else {}  # a delete answers 204, no body
            return body.get("data") if isinstance(body, dict) else body

        self._raise_for(method, response)

    def _raise_for(self, method: str, response: requests.Response) -> None:
        exc_type, message = error_payload(response)
        exc = _EXCEPTIONS_BY_TYPE.get(exc_type or "") or _EXCEPTIONS_BY_STATUS.get(response.status_code)
        if exc is None and 400 <= response.status_code < 500:
            exc = frappe.ValidationError
        if exc is None:
            _throw_unavailable(f"Mailroom error {response.status_code} ({method})", response.text)

        frappe.throw(message or _("Mailroom refused the request."), exc)


def verb_for(method: str) -> str:
    name = method.rsplit(".", 1)[-1]
    return next((verb for prefix, verb in VERB_BY_PREFIX.items() if name.startswith(prefix)), "POST")


def encoded(verb: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The verb to send and the request's payload.

    A read carries its parameters in the query string. One with a list or an object among them
    goes as a QUERY with a JSON body instead, as Mailroom allows: 500 addresses for
    ``get_quotas`` do not fit the request line gunicorn or nginx accept. A write sends a JSON
    body.
    """

    if verb == "GET" and not any(isinstance(v, list | dict) for v in params.values()):
        query = {k: v if isinstance(v, str) else json.dumps(v, default=str) for k, v in params.items()}
        return "GET", {"params": query}
    return ("QUERY" if verb == "GET" else verb), {"data": json.dumps(params, default=str)}


def error_payload(response: requests.Response) -> tuple[str | None, str | None]:
    """The type and message of the first error in Mailroom's ``{"errors": [...]}`` answer."""

    try:
        payload = response.json()
    except ValueError:
        return None, None
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not errors or not isinstance(errors[0], dict):
        return None, None

    exc_type, message = errors[0].get("type"), errors[0].get("message")
    return (
        exc_type if isinstance(exc_type, str) else None,
        frappe.utils.strip_html(str(message)).strip() if message else None,
    )


def _throw_unavailable(title: str, detail: str = "") -> None:
    """Reports Mailroom as unreachable, as the class the mail directory already catches.

    The Suite Cloud client is imported where used: this module is loaded on every site by
    ``directory.py``, and its import must not drag Suite Cloud's settings along.
    """

    from suite.mail.suite_cloud import SuiteCloudUnavailableError

    frappe.log_error(title=f"[Mailroom] {title}", message=(detail or "")[:4000])
    frappe.throw(_("Mailroom is unreachable; try again shortly."), SuiteCloudUnavailableError)


def get_mail_settings() -> dict | None:
    """The Mailroom credentials Suite Cloud holds for this site, or ``None`` when it has none.

    ``{mail_tenant, mail_tenant_secret, mailroom_url, jmap_url}``, asked of Suite Cloud's tenant
    API once per request and kept on ``frappe.local``: every directory call needs it, and a site
    without a Mail Tenant must not ask again on each one. A Suite Cloud that cannot answer counts
    as none, so the directory goes on through Suite Cloud as before.
    """

    if hasattr(frappe.local, _SETTINGS_ATTR):
        return getattr(frappe.local, _SETTINGS_ATTR) or None

    from suite.mail.suite_cloud import get_client as get_suite_cloud_client
    from suite.mail.suite_cloud import is_suite_cloud_configured

    settings = None
    if is_suite_cloud_configured():
        try:
            settings = get_suite_cloud_client().call("tenant.get_mail_settings")
        except Exception as e:
            frappe.log_error(
                title="[Mailroom] Could not read the mail settings from Suite Cloud", message=str(e)
            )
    setattr(frappe.local, _SETTINGS_ATTR, settings or {})
    return settings


def clear_mail_settings_cache() -> None:
    """Forgets the settings and the client of this request, after a change to the credentials."""

    for attr in (_SETTINGS_ATTR, "mailroom_client"):
        if hasattr(frappe.local, attr):
            delattr(frappe.local, attr)


def has_mailroom_credentials() -> bool:
    """Whether this site talks to Mailroom itself: its tenant has a Mail Tenant secret."""

    settings = get_mail_settings() or {}
    return bool(settings.get("mail_tenant") and settings.get("mail_tenant_secret"))


def mailroom_url(settings: dict | None = None) -> str | None:
    """Mailroom's URL for this site: the one Suite Cloud reports, else the one saved here.

    Suite Cloud leaves it empty while Mailroom has not placed the tenant yet, so the site may
    carry it itself — ``mailroom_url`` on Suite Settings, or in the site's config.
    """

    if settings is None:
        settings = get_mail_settings() or {}
    return settings.get("mailroom_url") or _saved_mailroom_url()


def _saved_mailroom_url() -> str | None:
    return frappe.db.get_single_value("Suite Settings", "mailroom_url") or frappe.conf.get("mailroom_url")


def get_client() -> MailroomClient:
    """This site's Mailroom client, built once per request. The seam tests replace."""

    client = getattr(frappe.local, "mailroom_client", None)
    if client is not None:
        return client

    settings = get_mail_settings() or {}
    if not (settings.get("mail_tenant") and settings.get("mail_tenant_secret")):
        frappe.throw(_("This site has no Mail Tenant, so Mailroom cannot be called."))
    url = mailroom_url(settings)
    if not url:
        frappe.throw(_("Mailroom's URL is unknown: set it on Suite Cloud, or as mailroom_url on this site."))

    client = MailroomClient(
        url, settings["mail_tenant"], settings["mail_tenant_secret"], verify_ssl=_verify_ssl()
    )
    frappe.local.mailroom_client = client
    return client


def _verify_ssl() -> bool:
    from frappe.utils import cint

    from suite.mail.utils import get_config

    return bool(cint(get_config("verify_ssl")))


def get_domains() -> list[dict]:
    """The tenant's domains, as Mailroom holds them; never from a cache."""

    return get_client().call("mail.domains.list_domains")


def get_account(email: str) -> dict:
    return get_client().call("mail.accounts.get_account", email=email)


def account_exists(email: str) -> bool:
    try:
        get_account(email)
    except frappe.DoesNotExistError:
        return False
    return True


def create_account(
    email: str,
    password: str,
    display_name: str | None = None,
    aliases: list[str] | None = None,
    groups: list[str] | None = None,
    mailing_lists: list[str] | None = None,
    disk_quota_gb: float | None = None,
    locale: str | None = None,
    time_zone: str | None = None,
    disable_receiving: bool = False,
) -> dict:
    """Creates the account and returns its payload, with the app password (shown once).

    Mailroom creates the mailbox without any app password, which the site needs to sign the user
    in to the mail server: one is minted right after, and replaces the one minted before. A failure
    there removes the mailbox again, or every retry would meet "already exists".
    """

    client = get_client()
    account = client.call(
        "mail.accounts.create_account",
        email=email,
        password=password,
        display_name=display_name,
        aliases=aliases or None,
        groups=groups or None,
        mailing_lists=mailing_lists or None,
        disk_quota_gb=disk_quota_gb,
        locale=locale,
        time_zone=time_zone,
        disable_receiving=bool(disable_receiving),
    )
    try:
        rotated = client.call("mail.accounts.rotate_app_password", email=email)
    except Exception:
        with suppress(Exception):
            delete_account_by_email(email)
        raise
    return {**account, "app_password": rotated["app_password"]}


def set_password(email: str, password: str) -> None:
    get_client().call("mail.accounts.set_password", email=email, password=password)


def update_password(user: str | None = None, new_password: str | None = None) -> None:
    """Sets the password of the user's mail account (no-op if they have none)."""

    from suite.mail.utils.user import get_account_email

    if email := get_account_email(user):
        set_password(email, new_password)


def delete_account_by_email(email: str) -> None:
    try:
        get_client().call("mail.accounts.delete_account", email=email)
    except frappe.DoesNotExistError:
        pass  # already gone: nothing to delete


def set_enabled(email: str, enabled: bool) -> None:
    get_client().call("mail.accounts.set_account_enabled", email=email, enabled=bool(enabled))


def set_account_enabled(user: str, enabled: bool) -> None:
    """Locks or unlocks the user's mail account; a locked one keeps receiving mail."""

    from suite.mail.utils.user import get_account_email

    if email := get_account_email(user):
        set_enabled(email, enabled)
