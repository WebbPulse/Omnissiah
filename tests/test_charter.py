"""Tests for the exploratory QA charter: manifest validation, the model and navigation."""

import json
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from omnissiah.core.charter import (
    BASELINE_FORBIDDEN,
    QaAction,
    QaCharter,
    SecretRef,
    SecretStore,
)
from omnissiah.core.manifest import ManifestError, parse_manifest, validate

GATE = "example-staging-gate.auth.us-west-2.amazoncognito.com"

CHARTER: dict[str, Any] = {
    "target_url": "https://staging.example.com/app",
    "allowed_hosts": ["staging.example.com", GATE, "*.cdn.example.com"],
    "accounts": [
        {
            "name": "alice",
            "description": "Workspace admin.",
            "secret": {"store": "aws-secrets-manager", "id": "example/staging/qa-alice"},
        },
        {"name": "bob", "secret": {"store": "environment", "id": "QA_BOB"}},
    ],
    "allowed_actions": ["navigate", "snapshot", "click", "login"],
    "forbidden": [
        {
            "id": "payment",
            "description": "Never touch billing.",
            "paths": ["/billing", "/billing/**"],
        },
        {"id": "admin", "description": "Stay out of the admin console.", "paths": ["/admin/**"]},
    ],
    "focus": ["issue creation", "search"],
    "budget": {"max_tokens": 2_000_000, "max_minutes": 30, "max_pages": 200},
}


def _document(charter: dict[str, Any] | None, **scope: Any) -> dict[str, Any]:  # noqa: ANN401
    """Build a one-scope manifest document carrying a charter.

    Args:
        charter: The `qa_charter` mapping, or None to leave it out.
        **scope: Extra scope fields.

    Returns:
        The document.
    """
    entry: dict[str, Any] = {
        "id": "web",
        "tracker": {"kind": "project", "id": "WEB"},
        "repos": [{"repo": "WebbPulse/web", "paths": ["**"]}],
        "checks": [],
        "model": "claude-opus-5-5",
        **scope,
    }
    if charter is not None:
        entry["qa_charter"] = charter
    return {"version": 1, "scopes": [entry]}


def _charter(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
    """Copy the valid charter with some fields replaced or, when None, removed.

    Args:
        **changes: The fields to replace, None to remove one.

    Returns:
        The charter mapping.
    """
    charter = {**CHARTER, **changes}
    return {key: value for key, value in charter.items() if value is not None}


def _parse(document: dict[str, Any]) -> QaCharter:
    """Parse a document and return its only scope's charter.

    Args:
        document: The manifest document.

    Returns:
        The charter.
    """
    charter = parse_manifest(json.dumps(document)).scopes[0].qa_charter
    assert charter is not None
    return charter


@pytest.fixture
def charter() -> QaCharter:
    """The valid charter, parsed."""
    return _parse(_document(CHARTER))


def test_valid_charter_builds_typed_model(charter: QaCharter) -> None:
    """A valid charter parses into the typed model with every field carried over."""
    assert charter.target_url == "https://staging.example.com/app"
    assert charter.allowed_hosts == ("staging.example.com", GATE, "*.cdn.example.com")
    assert [account.name for account in charter.accounts] == ["alice", "bob"]
    assert charter.account("alice").secret == SecretRef(
        SecretStore.AWS_SECRETS_MANAGER, "example/staging/qa-alice"
    )
    assert charter.account("alice").description == "Workspace admin."
    assert charter.account("bob").secret == SecretRef(SecretStore.ENVIRONMENT, "QA_BOB")
    assert charter.focus == ("issue creation", "search")
    assert charter.budget.max_tokens == 2_000_000
    assert charter.budget.max_minutes == 30
    assert charter.budget.max_pages == 200
    with pytest.raises(KeyError):
        charter.account("carol")


def test_scope_without_charter_has_none() -> None:
    """A scope that leaves the charter out has no charter."""
    assert parse_manifest(json.dumps(_document(None))).scopes[0].qa_charter is None


def test_allowed_actions_gate_what_a_session_may_do(charter: QaCharter) -> None:
    """Only the listed actions are allowed."""
    assert charter.allowed_actions == (
        QaAction.NAVIGATE,
        QaAction.SNAPSHOT,
        QaAction.CLICK,
        QaAction.LOGIN,
    )
    assert charter.allows(QaAction.CLICK)
    assert not charter.allows(QaAction.FILL)


def test_forbidden_always_carries_the_baseline(charter: QaCharter) -> None:
    """The baseline deny list is merged in, and a declared entry replaces its namesake."""
    by_id = {action.id: action for action in charter.forbidden}
    assert set(by_id) == {"admin", "delete-account", "payment", "real-email"}
    assert [action.id for action in charter.forbidden] == sorted(by_id)
    assert by_id["payment"].description == "Never touch billing."
    assert by_id["payment"].paths == ("/billing", "/billing/**")
    baseline = {action.id: action for action in BASELINE_FORBIDDEN}
    assert by_id["delete-account"] == baseline["delete-account"]


def test_forbidden_defaults_to_the_baseline() -> None:
    """A charter with no deny list still forbids every baseline action."""
    charter = _parse(_document(_charter(forbidden=None)))
    assert {action.id for action in charter.forbidden} == {
        action.id for action in BASELINE_FORBIDDEN
    }


def test_spend_defaults_to_the_scope_turn_cap() -> None:
    """A charter that names no spend takes the scope's per-turn limit."""
    document = _document(CHARTER, turn_limits={"max_budget_usd": 3})
    assert _parse(document).budget.max_budget_usd == 3.0


def test_spend_within_the_scope_turn_cap_is_kept() -> None:
    """A spend at or under the scope's per-turn limit is accepted as written."""
    budget = {**CHARTER["budget"], "max_budget_usd": 2.5}
    document = _document(_charter(budget=budget), turn_limits={"max_budget_usd": 2.5})
    assert _parse(document).budget.max_budget_usd == 2.5


@pytest.mark.parametrize(
    ("turn_limits", "spend", "cap"),
    [({"max_budget_usd": 2}, 3, "2"), (None, 6, "5.0")],
)
def test_rejects_spend_over_the_scope_turn_cap(
    turn_limits: dict[str, Any] | None, spend: float, cap: str
) -> None:
    """A spend above the scope's per-turn limit, explicit or default, is rejected."""
    budget = {**CHARTER["budget"], "max_budget_usd": spend}
    extra = {} if turn_limits is None else {"turn_limits": turn_limits}
    problems = validate(_document(_charter(budget=budget), **extra))
    expected = (
        f"scopes[0].qa_charter.budget: max_budget_usd {spend} exceeds the scope's "
        f"turn_limits.max_budget_usd {cap}"
    )
    assert problems == [expected]


@pytest.mark.parametrize(
    "target",
    ["https:///app", "/app", "staging.example.com/app", "https://"],
)
def test_rejects_target_without_host(target: str) -> None:
    """A target URL with no host is rejected."""
    problems = validate(_document(_charter(target_url=target)))
    assert len(problems) == 1
    assert problems[0].startswith("scopes[0].qa_charter: target_url")


def test_rejects_missing_target() -> None:
    """A charter must name a target URL."""
    problems = validate(_document(_charter(target_url=None)))
    assert problems == ["scopes[0].qa_charter: 'target_url' is a required property"]


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("https://evil.example.net/", "target_url host 'evil.example.net' is not in allowed_hosts"),
        ("ftp://staging.example.com/", "is not an absolute http or https URL"),
        ("https://user:pw@staging.example.com/", "carries credentials"),
    ],
)
def test_rejects_target_off_the_allow_list(target: str, message: str) -> None:
    """The target must be an http or https URL on an allowed host, without credentials."""
    problems = validate(_document(_charter(target_url=target)))
    assert len(problems) == 1
    assert message in problems[0]


@pytest.mark.parametrize("hosts", [[], None])
def test_rejects_empty_or_missing_allow_list(hosts: list[str] | None) -> None:
    """A charter must allow at least one host."""
    problems = validate(_document(_charter(allowed_hosts=hosts)))
    assert problems
    assert all(problem.startswith("scopes[0].qa_charter") for problem in problems)
    assert any("allowed_hosts" in problem for problem in problems)


def test_rejects_empty_action_allow_list() -> None:
    """A charter must allow at least one action."""
    problems = validate(_document(_charter(allowed_actions=[])))
    assert problems == ["scopes[0].qa_charter.allowed_actions: [] should be non-empty"]


@pytest.mark.parametrize("host", ["Staging.Example.com", "https://staging.example.com", "*"])
def test_rejects_malformed_host(host: str) -> None:
    """Allow-list entries are bare lower-case host names."""
    problems = validate(_document(_charter(allowed_hosts=[host, "staging.example.com"])))
    assert problems == [f"scopes[0].qa_charter.allowed_hosts[0]: {host!r} is not a valid host name"]


def test_rejects_credentials_in_an_account() -> None:
    """An account holds only a secret reference; any other field is rejected."""
    accounts = [{**CHARTER["accounts"][0], "password": "hunter2"}]
    problems = validate(_document(_charter(accounts=accounts)))
    assert len(problems) == 1
    assert problems[0].startswith("scopes[0].qa_charter.accounts[0]: Additional properties")


def test_rejects_inline_secret_value() -> None:
    """A secret reference cannot carry extra fields such as the value."""
    secret = {"store": "aws-secrets-manager", "id": "qa/alice", "value": "hunter2"}
    accounts = [{"name": "alice", "secret": secret}]
    problems = validate(_document(_charter(accounts=accounts)))
    assert len(problems) == 1
    assert problems[0].startswith("scopes[0].qa_charter.accounts[0].secret: Additional")


@pytest.mark.parametrize(
    ("secret", "title"),
    [
        ({"store": "environment", "id": "qa-bob"}, "environment variable name"),
        ({"store": "aws-secrets-manager", "id": "has spaces"}, "secret name or ARN"),
    ],
)
def test_rejects_malformed_secret_id(secret: dict[str, str], title: str) -> None:
    """A secret id must fit its store's naming rules."""
    problems = validate(_document(_charter(accounts=[{"name": "bob", "secret": secret}])))
    assert problems == [
        f"scopes[0].qa_charter.accounts[0].secret.id: {secret['id']!r} is not a valid {title}"
    ]


def test_rejects_unknown_secret_store() -> None:
    """Only the supported secret stores are accepted."""
    secret = {"store": "plaintext", "id": "x"}
    problems = validate(_document(_charter(accounts=[{"name": "bob", "secret": secret}])))
    assert any("secret.store" in problem for problem in problems)


def test_rejects_duplicate_account_names_and_forbidden_ids() -> None:
    """Account names and forbidden ids are unique within a charter."""
    account = CHARTER["accounts"][1]
    forbidden = {"id": "admin", "description": "No."}
    problems = validate(
        _document(_charter(accounts=[account, account], forbidden=[forbidden, forbidden]))
    )
    assert problems == [
        "scopes[0].qa_charter.accounts[1].name: 'bob' is already used by [0]",
        "scopes[0].qa_charter.forbidden[1].id: 'admin' is already used by [0]",
    ]


@pytest.mark.parametrize(
    "budget",
    [
        {"max_tokens": 1, "max_minutes": 1},
        {"max_tokens": 0, "max_minutes": 1, "max_pages": 1},
        {"max_tokens": 1, "max_minutes": 241, "max_pages": 1},
        {"max_tokens": 1, "max_minutes": 1, "max_pages": 1, "max_budget_usd": 0},
    ],
)
def test_rejects_incomplete_or_out_of_range_budget(budget: dict[str, int]) -> None:
    """Every budget cap is required and bounded."""
    problems = validate(_document(_charter(budget=budget)))
    assert len(problems) == 1
    assert problems[0].startswith("scopes[0].qa_charter.budget")


@pytest.mark.parametrize(
    "url",
    [
        "https://staging.example.com/app/issues?q=1",
        "https://STAGING.example.com./",
        f"https://{GATE}/login?redirect_uri=https%3A%2F%2Fevil.example.net",
        "https://img.cdn.example.com/a.png",
        "http://staging.example.com:8080/",
        "about:blank",
        "https://staging.example.com/billing-history",
    ],
)
def test_navigation_allowed_on_allowed_hosts(charter: QaCharter, url: str) -> None:
    """The runner may load pages and subresources on allowed hosts, gate included."""
    assert charter.check_navigation(url).allowed


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://evil.example.net/", "evil.example.net is not an allowed host"),
        ("https://staging.example.com.evil.net/", "is not an allowed host"),
        ("https://staging.example.com@evil.example.net/", "carries credentials"),
        ("https://cdn.example.com/", "cdn.example.com is not an allowed host"),
        ("javascript:alert(1)", "is not an absolute http or https URL"),
        ("data:text/html,hi", "is not an absolute http or https URL"),
        ("file:///etc/passwd", "is not an absolute http or https URL"),
        ("https:///app", "has no host"),
        ("https://staging.example.com/billing", "/billing is forbidden by payment"),
        ("https://staging.example.com/billing/plans", "/billing/plans is forbidden by payment"),
        ("https://staging.example.com/bill%69ng/x", "/billing/x is forbidden by payment"),
        ("https://staging.example.com//app/../billing/x", "/billing/x is forbidden by payment"),
        ("https://staging.example.com/admin/users", "/admin/users is forbidden by admin"),
    ],
)
def test_navigation_refused_off_host_or_forbidden(
    charter: QaCharter, url: str, reason: str
) -> None:
    """The runner refuses other hosts, other schemes, credentials and forbidden paths."""
    verdict = charter.check_navigation(url)
    assert not verdict.allowed
    assert reason in verdict.reason


@given(
    st.from_regex(r"[a-z][a-z0-9-]{0,20}(\.[a-z][a-z0-9-]{0,10}){1,3}", fullmatch=True),
    st.sampled_from(["http", "https"]),
)
def test_any_host_off_the_allow_list_is_refused(host: str, scheme: str) -> None:
    """Every URL whose host no entry matches is refused."""
    charter = _parse(_document(CHARTER))
    verdict = charter.check_navigation(f"{scheme}://{host}/")
    assert verdict.allowed == charter.host_allowed(host)


def test_manifest_error_names_the_charter() -> None:
    """Loading an invalid charter raises with the charter's location."""
    with pytest.raises(ManifestError) as raised:
        parse_manifest(json.dumps(_document(_charter(allowed_hosts=[]))), "m.yaml")
    assert raised.value.problems[0].startswith("m.yaml: scopes[0].qa_charter")


def test_ephemeral_identity_account_names_its_signing_key() -> None:
    """An ephemeral-identity account parses with the KMS key it signs with as its id."""
    accounts = [
        *CHARTER["accounts"],
        {"name": "carol", "secret": {"store": "ephemeral-identity", "id": "alias/qa-identity"}},
    ]
    charter = _parse(_document(_charter(accounts=accounts)))
    assert charter.account("carol").secret == SecretRef(
        SecretStore.EPHEMERAL_IDENTITY, "alias/qa-identity"
    )


def test_unknown_secret_store_is_rejected() -> None:
    """A secret store outside the enum fails manifest validation."""
    accounts = [{"name": "dave", "secret": {"store": "vault", "id": "qa/dave"}}]
    with pytest.raises(ManifestError):
        _parse(_document(_charter(accounts=accounts)))
