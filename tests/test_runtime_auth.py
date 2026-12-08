"""Tests for runtime auth: secret redaction and the SDK environment."""

import copy
import logging
import pickle

import pytest

from omnissiah.core import AUTH_VARIABLES, AuthMode, RuntimeConfig, Secret

TOKEN = "sk-ant-oat01-do-not-print"  # noqa: S105
STRAY = {
    "ANTHROPIC_API_KEY": "stray",
    "ANTHROPIC_AUTH_TOKEN": "stray",
    "CLAUDE_CODE_USE_VERTEX": "1",
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "PATH": "/usr/bin",
}


def test_secret_never_prints(caplog: pytest.LogCaptureFixture) -> None:
    """A secret's repr, str, format and log output are redacted."""
    secret = Secret(TOKEN)
    caplog.set_level(logging.INFO)
    logging.getLogger("test").info("token %s %r", secret, secret)
    rendered = [repr(secret), str(secret), f"{secret}", f"{secret!r}", caplog.text]
    assert all(TOKEN not in text for text in rendered)
    assert secret.reveal() == TOKEN


def test_secret_cannot_be_pickled_or_copied() -> None:
    """A secret refuses pickling and copying, so it cannot leave the process by accident."""
    secret = Secret(TOKEN)
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    with pytest.raises(TypeError):
        copy.copy(secret)


def test_secret_rejects_empty() -> None:
    """An empty credential is rejected."""
    with pytest.raises(ValueError, match="empty"):
        Secret("")


def test_oauth_env_sets_token_and_unsets_everything_that_outranks_it() -> None:
    """The OAuth token reaches the SDK and no stray variable can outrank it."""
    config = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
    env = config.sdk_env(Secret(TOKEN))
    assert TOKEN not in repr(env)
    materialized = env.materialize(STRAY)
    assert materialized == {
        "PATH": "/usr/bin",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "218000",
        "CLAUDE_CODE_OAUTH_TOKEN": TOKEN,
    }


def test_api_key_env() -> None:
    """An API key is passed as ANTHROPIC_API_KEY with the other auth variables unset."""
    config = RuntimeConfig(model="m", auth_mode=AuthMode.API_KEY)
    materialized = config.sdk_env(Secret(TOKEN)).materialize(STRAY)
    assert materialized["ANTHROPIC_API_KEY"] == TOKEN
    assert set(materialized) & AUTH_VARIABLES == {"ANTHROPIC_API_KEY"}


def test_bedrock_env_uses_the_aws_chain() -> None:
    """Bedrock sets its flag and region and carries no secret."""
    config = RuntimeConfig(
        model="us.anthropic.claude-opus-5-5",
        auth_mode=AuthMode.BEDROCK,
        aws_region="us-east-1",
        autocompact_window_tokens=300_000,
    )
    env = config.sdk_env(None)
    assert env.secret is None
    materialized = env.materialize(STRAY)
    assert set(materialized) & AUTH_VARIABLES == {"CLAUDE_CODE_USE_BEDROCK"}
    assert materialized["AWS_REGION"] == "us-east-1"
    assert materialized["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "300000"


def test_credential_must_match_the_mode() -> None:
    """Token modes need a credential and Bedrock refuses one."""
    oauth = RuntimeConfig(model="m", auth_mode=AuthMode.SUBSCRIPTION)
    with pytest.raises(ValueError, match="requires a credential"):
        oauth.sdk_env(None)
    bedrock = RuntimeConfig(model="m", auth_mode=AuthMode.BEDROCK, aws_region="us-east-1")
    with pytest.raises(ValueError, match="AWS chain"):
        bedrock.sdk_env(Secret(TOKEN))


@pytest.mark.parametrize(
    ("mode", "region", "window", "match"),
    [
        (AuthMode.SUBSCRIPTION, None, 99_999, "at least"),
        (AuthMode.BEDROCK, None, 218_000, "aws_region"),
        (AuthMode.SUBSCRIPTION, "us-east-1", 218_000, "aws_region"),
    ],
)
def test_config_validation(mode: AuthMode, region: str | None, window: int, match: str) -> None:
    """The window must meet the SDK minimum and the region must match the mode."""
    with pytest.raises(ValueError, match=match):
        RuntimeConfig(
            model="m", auth_mode=mode, aws_region=region, autocompact_window_tokens=window
        )
