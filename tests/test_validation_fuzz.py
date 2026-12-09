"""Fuzz the manifest and local config loaders: they accept or reject, never crash.

Seeds are valid documents. The #90 mutation strategies change them a few fields at a
time, so the fuzzing reaches the checks behind the schema, and every result is either a
typed model or the loader's own error listing at least one problem.
"""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Final

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from omnissiah.core.manifest import Manifest, ManifestError, parse_manifest
from omnissiah.local.config import ConfigError, LocalConfig, load_config, override_variable
from tests.adapters.test_normalizer_fuzz import Json, mutations

if TYPE_CHECKING:
    from pathlib import Path

FUZZ: Final = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.function_scoped_fixture,
    ],
)
MANIFEST_SEED: Final[dict[str, Json]] = {
    "version": 1,
    "scopes": [
        {
            "id": "core",
            "description": "The core package.",
            "tracker": {"kind": "project", "id": "OMNI"},
            "repos": [
                {
                    "repo": "WebbPulse/Omnissiah",
                    "paths": ["src/**", "pyproject.toml"],
                    "verification": {"pytest": {"command": ["uv", "run", "pytest"]}},
                }
            ],
            "checks": ["pytest", "ruff"],
            "autonomy": "propose",
            "model": "claude-opus-5-5",
            "traffic": {"debounce_seconds": 30, "max_delay_seconds": 300},
            "turn_limits": {"max_budget_usd": 5},
            "qa_charter": {
                "target_url": "https://staging.example.com/",
                "allowed_hosts": ["staging.example.com"],
                "allowed_actions": ["navigate", "click"],
                "accounts": [{"name": "qa", "secret": {"store": "environment", "id": "QA_LOGIN"}}],
                "forbidden": [{"id": "billing", "description": "Pay.", "paths": ["/billing/**"]}],
                "budget": {
                    "max_tokens": 100000,
                    "max_minutes": 20,
                    "max_pages": 50,
                    "max_budget_usd": 2,
                },
            },
        }
    ],
    "verification": {"ruff": {"command": ["uv", "run", "ruff", "check"]}},
}
CONFIG_SEED: Final[dict[str, Json]] = {
    "manifest": "manifest.yaml",
    "data_dir": "data",
    "daily_budget_usd": 25,
    "tracker": {"kind": "standupless", "workspace_id": "ws-1"},
    "auth": {"mode": "oauth_token"},
    "github": {"app_id": "1", "app_slug": "omnissiah", "private_key_file": "app.pem"},
}


def _scalar(value: bool | float | str) -> str:  # noqa: FBT001
    """Render a JSON scalar as a TOML value.

    Args:
        value: The scalar.

    Returns:
        The TOML text.
    """
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and math.isnan(value):
        return "nan"
    if isinstance(value, float) and math.isinf(value):
        return "inf" if value > 0 else "-inf"
    return repr(value)


def _toml(value: Json) -> str | None:
    """Render a JSON value as a TOML value, inline tables included.

    Args:
        value: The value.

    Returns:
        The TOML text, or None for null, which TOML cannot hold.
    """
    if value is None:
        return None
    if isinstance(value, list):
        items = (_toml(item) for item in value)
        return f"[{', '.join(item for item in items if item is not None)}]"
    if isinstance(value, dict):
        pairs = ((key, _toml(item)) for key, item in value.items())
        return f"{{{', '.join(f'{json.dumps(k)} = {v}' for k, v in pairs if v is not None)}}}"
    return _scalar(value)


def _config_text(document: dict[str, Json]) -> str:
    """Render a config document as a TOML file, tables inline.

    Args:
        document: The config document.

    Returns:
        The TOML text, with null settings left out.
    """
    lines = (
        f"{json.dumps(key)} = {rendered}"
        for key, value in document.items()
        if (rendered := _toml(value)) is not None
    )
    return "\n".join(lines)


def test_the_seeds_are_valid(tmp_path: Path) -> None:
    """Both seeds load, so mutations start from an accepted document."""
    assert isinstance(parse_manifest(json.dumps(MANIFEST_SEED)), Manifest)
    path = tmp_path / "config.toml"
    path.write_text(_config_text(CONFIG_SEED))
    assert isinstance(load_config(path, {}), LocalConfig)


@FUZZ
@given(document=mutations(MANIFEST_SEED))
def test_manifests_parse_or_list_their_problems(document: dict[str, Json]) -> None:
    """A mutated manifest is a `Manifest` or a `ManifestError` with problems."""
    try:
        manifest = parse_manifest(json.dumps(document), "m.yaml")
    except ManifestError as error:
        problems = error.problems
    else:
        assert manifest.scopes
        return
    assert problems
    assert all(problem.startswith("m.yaml: ") for problem in problems)


@FUZZ
@given(document=mutations(CONFIG_SEED))
def test_configs_load_or_list_their_problems(tmp_path: Path, document: dict[str, Json]) -> None:
    """A mutated config is a `LocalConfig` or a `ConfigError` with problems."""
    path = tmp_path / "config.toml"
    path.write_text(_config_text(document), encoding="utf-8", errors="surrogatepass")
    try:
        config = load_config(path, {})
    except ConfigError as error:
        problems = error.problems
    else:
        assert config.manifest.is_absolute()
        return
    assert problems


PATH_KEYS: Final = ("manifest", "data_dir", "github.private_key_file", "github.workspace_dir")
HOSTILE_PATHS: Final = ("~", "~/x", "~no-such-user-omnissiah/x", "a\0b", "/", "..", "\\\\?\\C:")
BASE_CONFIG: Final = """\
manifest = "m.yaml"
[tracker]
kind = "standupless"
[github]
app_id = "1"
app_slug = "a"
private_key_file = "k.pem"
"""


@FUZZ
@given(
    key=st.sampled_from(PATH_KEYS),
    value=st.sampled_from(HOSTILE_PATHS) | st.text(max_size=40),
)
def test_any_path_setting_loads_or_lists_its_problems(tmp_path: Path, key: str, value: str) -> None:
    """Whatever a path setting holds, the loader accepts it or names the problem."""
    path = tmp_path / "config.toml"
    path.write_text(BASE_CONFIG, encoding="utf-8")
    try:
        config = load_config(path, {override_variable(key): value})
    except ConfigError as error:
        problems = error.problems
    else:
        assert config.data_dir.is_absolute()
        return
    assert problems
