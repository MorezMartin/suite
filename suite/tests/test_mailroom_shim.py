"""Tests of the Mailroom shim: the wire format Mailroom's own API documents, without a network.

Frappe is not installed on the forge host, and none is needed: the shim only uses its exception
classes, ``throw``, ``log_error`` and ``local``. A stub stands in for it there, and the suite's
own Frappe is used when the tests run inside a bench.
"""

import importlib
import json
import re
import sys
import types

import pytest
import responses

try:
    import frappe
except ModuleNotFoundError:  # the forge host: see the note above

    def _strip_html(text: str) -> str:
        return re.sub("<[^>]+>", "", text)

    def _install_frappe_stub() -> types.ModuleType:
        stub = types.ModuleType("frappe")

        class ValidationError(Exception):
            http_status_code = 417

        class PermissionError(ValidationError):
            pass

        class DoesNotExistError(ValidationError):
            pass

        class DuplicateEntryError(ValidationError):
            pass

        class TooManyRequestsError(ValidationError):
            pass

        def throw(message: str, exc: type[Exception] | None = None) -> None:
            raise (exc or ValidationError)(message)

        def log_error(message: str | None = None, title: str | None = None) -> None:
            pass  # nothing to write to on the forge host

        stub.ValidationError = ValidationError
        stub.PermissionError = PermissionError
        stub.DoesNotExistError = DoesNotExistError
        stub.DuplicateEntryError = DuplicateEntryError
        stub.TooManyRequestsError = TooManyRequestsError
        stub.throw = throw
        stub.log_error = log_error
        stub._ = lambda message: message
        stub.local = types.SimpleNamespace()
        stub.conf = {}
        stub.db = types.SimpleNamespace(get_single_value=lambda doctype, field=None: None)
        stub.utils = types.SimpleNamespace(strip_html=_strip_html)
        return stub

    frappe = _install_frappe_stub()
    sys.modules["frappe"] = frappe

    # The shim names the "try again" class the mail directory already catches; that one lives in
    # the Suite Cloud client, which needs a whole bench. Only the class is needed here.
    _suite_cloud = types.ModuleType("suite.mail.suite_cloud")

    class _SuiteCloudUnavailableError(frappe.ValidationError):
        http_status_code = 503

    _suite_cloud.SuiteCloudUnavailableError = _SuiteCloudUnavailableError
    _suite_cloud.get_client = lambda: None
    _suite_cloud.is_suite_cloud_configured = lambda raise_exception=False: False
    sys.modules["suite.mail.suite_cloud"] = _suite_cloud

from suite.mail import mailroom
from suite.mail.suite_cloud import SuiteCloudUnavailableError

BASE = "https://mailroom.test"
TENANT = "0199e1a2-3b4c-7d5e-8f60-123456789abc"
SECRET = "tenant-secret"
SETTINGS = {
    "mail_tenant": TENANT,
    "mail_tenant_secret": SECRET,
    "mailroom_url": BASE,
    "jmap_url": "https://mail.test",
}
ACCOUNT_URL = f"{BASE}/api/v2/method/mailroom.api.mail.accounts."
DOMAINS_URL = f"{BASE}/api/v2/method/mailroom.api.mail.domains.list_domains"
NOT_FOUND = {"errors": [{"type": "DoesNotExistError", "message": "Account jane@acme.test was not found."}]}


def account_payload(**values) -> dict:
    payload = {
        "email": "jane@acme.test",
        "domain": "acme.test",
        "enabled": True,
        "disable_receiving": False,
        "display_name": "Jane Doe",
        "disk_quota_gb": 5,
        "aliases": [],
        "groups": [],
        "mailing_lists": [],
    }
    return {**payload, **values}


@pytest.fixture(autouse=True)
def request_scope():
    """Each test starts as a fresh request: no settings or client kept from the last one."""

    mailroom.clear_mail_settings_cache()
    yield
    mailroom.clear_mail_settings_cache()


@pytest.fixture
def client(monkeypatch) -> mailroom.MailroomClient:
    """The client a site with a Mail Tenant gets, built from the settings Suite Cloud reports."""

    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: dict(SETTINGS))
    monkeypatch.setattr(mailroom, "_verify_ssl", lambda: True)
    return mailroom.get_client()


@responses.activate
def test_get_account_answers_mailrooms_payload(client):
    responses.add(responses.GET, ACCOUNT_URL + "get_account", json={"data": account_payload()})

    account = mailroom.get_account("jane@acme.test")

    assert account == account_payload()
    request = responses.calls[0].request
    assert request.method == "GET"
    assert request.url == ACCOUNT_URL + "get_account?email=jane%40acme.test"


@responses.activate
def test_the_authorization_header_names_the_tenant_and_its_secret(client):
    responses.add(responses.GET, DOMAINS_URL, json={"data": []})

    mailroom.get_domains()

    request = responses.calls[0].request
    assert request.headers["Authorization"] == f"Tenant {TENANT}:{SECRET}"
    assert request.headers["Accept"] == "application/json"


@responses.activate
def test_get_account_404_raises_does_not_exist(client):
    responses.add(responses.GET, ACCOUNT_URL + "get_account", status=404, json=NOT_FOUND)

    with pytest.raises(frappe.DoesNotExistError):
        mailroom.get_account("jane@acme.test")


@responses.activate
def test_account_exists_reads_the_404_as_false(client):
    responses.add(responses.GET, ACCOUNT_URL + "get_account", json={"data": account_payload()})
    responses.add(responses.GET, ACCOUNT_URL + "get_account", status=404, json=NOT_FOUND)

    assert mailroom.account_exists("jane@acme.test") is True
    assert mailroom.account_exists("gone@acme.test") is False


@responses.activate
def test_create_account_sends_the_body_mailroom_documents(client):
    responses.add(
        responses.POST, ACCOUNT_URL + "create_account", status=201, json={"data": account_payload()}
    )
    responses.add(
        responses.POST, ACCOUNT_URL + "rotate_app_password", json={"data": {"app_password": "one-time"}}
    )

    account = mailroom.create_account(
        email="jane@acme.test",
        password="a-strong-password-9",
        display_name="Jane Doe",
        aliases=["j.doe@acme.test"],
        groups=["sales@acme.test"],
        mailing_lists=["all@acme.test"],
        disk_quota_gb=5,
        locale="fr",
        time_zone="Europe/Paris",
        disable_receiving=True,
    )

    create, rotate = (call.request for call in responses.calls)
    assert create.method == "POST"
    assert json.loads(create.body) == {
        "email": "jane@acme.test",
        "password": "a-strong-password-9",
        "display_name": "Jane Doe",
        "aliases": ["j.doe@acme.test"],
        "groups": ["sales@acme.test"],
        "mailing_lists": ["all@acme.test"],
        "disk_quota_gb": 5,
        "locale": "fr",
        "time_zone": "Europe/Paris",
        "disable_receiving": True,
    }
    # Mailroom creates the mailbox without an app password; the site needs one to sign in.
    assert rotate.method == "POST"
    assert json.loads(rotate.body) == {"email": "jane@acme.test"}
    assert account["app_password"] == "one-time"
    assert account["email"] == "jane@acme.test"


@responses.activate
def test_create_account_removes_the_mailbox_when_the_app_password_fails(client):
    responses.add(
        responses.POST, ACCOUNT_URL + "create_account", status=201, json={"data": account_payload()}
    )
    responses.add(responses.POST, ACCOUNT_URL + "rotate_app_password", status=502, json={"errors": []})
    responses.add(responses.DELETE, ACCOUNT_URL + "delete_account", status=204)

    with pytest.raises(SuiteCloudUnavailableError):
        mailroom.create_account(email="jane@acme.test", password="a-strong-password-9")

    assert responses.calls[-1].request.method == "DELETE"
    assert responses.calls[-1].request.url == ACCOUNT_URL + "delete_account"


@responses.activate
def test_delete_account_tolerates_a_mailbox_already_gone(client):
    responses.add(responses.DELETE, ACCOUNT_URL + "delete_account", status=404, json=NOT_FOUND)

    mailroom.delete_account_by_email("gone@acme.test")  # nothing to delete: no error

    assert responses.calls[0].request.method == "DELETE"


@pytest.mark.parametrize(
    ("method", "verb"),
    [
        ("mail.domains.list_domains", "GET"),
        ("mail.accounts.get_account", "GET"),
        ("mail.domains.check_domain", "GET"),
        ("mail.accounts.create_account", "POST"),
        ("mail.accounts.rotate_app_password", "POST"),
        ("mail.accounts.set_password", "PUT"),
        ("mail.accounts.set_account_enabled", "PUT"),
        ("mail.accounts.update_account", "PATCH"),
        ("mail.accounts.delete_account", "DELETE"),
        ("mail.accounts.remove_alias", "DELETE"),
    ],
)
def test_the_verb_follows_the_method_name(method, verb):
    assert mailroom.verb_for(method) == verb


@responses.activate
def test_set_password_is_a_put_with_a_json_body(client):
    responses.add(responses.PUT, ACCOUNT_URL + "set_password", json={"data": None})

    mailroom.set_password("jane@acme.test", "a-strong-password-9")

    request = responses.calls[0].request
    assert request.method == "PUT"
    assert json.loads(request.body) == {"email": "jane@acme.test", "password": "a-strong-password-9"}


def test_a_read_with_a_list_among_its_parameters_is_sent_as_a_query():
    verb, payload = mailroom.encoded("GET", {"emails": ["a@acme.test", "b@acme.test"]})

    assert verb == "QUERY"
    assert json.loads(payload["data"]) == {"emails": ["a@acme.test", "b@acme.test"]}


@pytest.mark.parametrize(
    ("status", "body", "exc"),
    [
        (404, {"errors": [{"type": "DoesNotExistError", "message": "gone"}]}, frappe.DoesNotExistError),
        (409, {"errors": [{"type": "DuplicateEntryError", "message": "taken"}]}, frappe.DuplicateEntryError),
        (422, {"errors": [{"type": "ValidationError", "message": "no"}]}, frappe.ValidationError),
        (403, {"errors": [{"type": "PermissionError", "message": "not yours"}]}, frappe.PermissionError),
        (
            429,
            {"errors": [{"type": "TooManyRequestsError", "message": "slow down"}]},
            frappe.TooManyRequestsError,
        ),
        (409, {"errors": []}, frappe.DuplicateEntryError),  # no type: the status decides
    ],
)
@responses.activate
def test_errors_are_re_raised_as_the_frappe_class_mailroom_names(client, status, body, exc):
    responses.add(responses.GET, ACCOUNT_URL + "get_account", status=status, json=body)

    with pytest.raises(exc):
        mailroom.get_account("jane@acme.test")


def test_has_mailroom_credentials_needs_both_the_id_and_the_secret(monkeypatch):
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: dict(SETTINGS))
    assert mailroom.has_mailroom_credentials() is True

    mailroom.clear_mail_settings_cache()
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: {**SETTINGS, "mail_tenant_secret": None})
    assert mailroom.has_mailroom_credentials() is False


def test_a_site_without_a_mail_tenant_has_no_credentials(monkeypatch):
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: None)

    assert mailroom.has_mailroom_credentials() is False


def test_the_mailroom_url_falls_back_to_the_site_when_suite_cloud_has_none(monkeypatch):
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: {**SETTINGS, "mailroom_url": None})
    monkeypatch.setattr(mailroom, "_saved_mailroom_url", lambda: "https://mailroom.mhtraiteur.fr")

    assert mailroom.mailroom_url() == "https://mailroom.mhtraiteur.fr"


def test_the_mailroom_url_from_suite_cloud_wins(monkeypatch):
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: dict(SETTINGS))
    monkeypatch.setattr(mailroom, "_saved_mailroom_url", lambda: "https://other.test")

    assert mailroom.mailroom_url() == BASE


def test_the_client_builds_the_tenant_api_url_and_keeps_the_timeouts(monkeypatch):
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: dict(SETTINGS))
    monkeypatch.setattr(mailroom, "_verify_ssl", lambda: True)

    client = mailroom.get_client()

    assert client.base_url == BASE
    assert client.timeout == (10, 30)
    assert mailroom.get_client() is client  # built once per request


def test_a_site_without_a_mailroom_url_says_so(monkeypatch):
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: {**SETTINGS, "mailroom_url": None})
    monkeypatch.setattr(mailroom, "_saved_mailroom_url", lambda: None)
    monkeypatch.setattr(mailroom, "_verify_ssl", lambda: True)

    with pytest.raises(frappe.ValidationError):
        mailroom.get_client()


SUITE_CLOUD_DOMAINS = [{"domain": "acme.test", "enabled": True, "is_verified": True}]


class _SuiteCloudStub:
    """The Suite Cloud client as the mail directory reaches it: it records what it is asked."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, **kwargs):
        self.calls.append((method, kwargs))
        return SUITE_CLOUD_DOMAINS


def _directory_with_its_services_stubbed(monkeypatch):
    """``suite.mail.directory`` behind the same stubs: the modules it imports need a bench."""

    utils = types.ModuleType("suite.mail.utils")
    utils.log_mail_error = lambda message=None: None
    user = types.ModuleType("suite.mail.utils.user")
    user.get_account_email = lambda user=None: None
    utils.user = user
    monkeypatch.setitem(sys.modules, "suite.mail.utils", utils)
    monkeypatch.setitem(sys.modules, "suite.mail.utils.user", user)
    monkeypatch.delitem(sys.modules, "suite.mail.directory", raising=False)

    return importlib.import_module("suite.mail.directory")


@pytest.mark.parametrize(
    "settings",
    [None, {}, {"mail_tenant": TENANT, "mail_tenant_secret": None}],
    ids=["no-settings", "no-mail-tenant", "no-secret"],
)
def test_a_site_without_a_mail_tenant_reads_its_domains_from_suite_cloud(monkeypatch, settings):
    """Non-regression: Mailroom stays silent unless the tenant has both a Mail Tenant and its
    secret, so a site it does not host keeps the Suite Cloud directory it always had."""

    directory = _directory_with_its_services_stubbed(monkeypatch)
    suite_cloud = _SuiteCloudStub()
    monkeypatch.setattr(mailroom, "get_mail_settings", lambda: settings)
    monkeypatch.setattr(mailroom, "get_domains", lambda: pytest.fail("Mailroom must not be called"))
    monkeypatch.setattr(directory, "get_client", lambda: suite_cloud)

    assert mailroom.has_mailroom_credentials() is False
    assert directory.get_domains() == SUITE_CLOUD_DOMAINS
    assert suite_cloud.calls == [("mail.domains.list_domains", {})]


def test_settings_suite_cloud_refuses_to_report_still_keep_the_suite_cloud_path(monkeypatch):
    """``tenant.get_mail_settings`` failing is an ordinary site as far as the shim goes: it reads
    it as "no Mail Tenant" rather than turning a Mailroom-less site's directory into an error."""

    directory = _directory_with_its_services_stubbed(monkeypatch)
    suite_cloud = _SuiteCloudStub()
    suite_cloud_api = sys.modules["suite.mail.suite_cloud"]

    def refuse(*args, **kwargs):
        raise RuntimeError("suite cloud could not answer")

    monkeypatch.setattr(suite_cloud_api, "is_suite_cloud_configured", lambda raise_exception=False: True)
    monkeypatch.setattr(suite_cloud_api, "get_client", lambda: types.SimpleNamespace(call=refuse))
    monkeypatch.setattr(mailroom, "get_domains", lambda: pytest.fail("Mailroom must not be called"))
    monkeypatch.setattr(directory, "get_client", lambda: suite_cloud)

    assert mailroom.has_mailroom_credentials() is False
    assert directory.get_domains() == SUITE_CLOUD_DOMAINS
    assert suite_cloud.calls == [("mail.domains.list_domains", {})]
