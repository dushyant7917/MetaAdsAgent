"""Settings loader. YAML in config/settings.yaml, path values expanded, optional env override."""
from __future__ import annotations

import copy
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings:
    """Read-only attribute view over a nested dict: settings.video.fps."""

    def __init__(self, data: dict[str, Any]):
        self._data = data

    def __getattr__(self, name: str) -> Any:
        try:
            value = self._data[name]
        except KeyError:
            raise AttributeError(name) from None
        return Settings(value) if isinstance(value, dict) else value

    def __getitem__(self, name: str) -> Any:
        return self._data[name]

    def __contains__(self, name: object) -> bool:
        return name in self._data

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def get(self, name: str, default: Any = None) -> Any:
        return self._data.get(name, default)

    def items(self):
        return self._data.items()

    def to_dict(self) -> dict[str, Any]:
        return self._data


def resolve_path(value: str) -> str:
    path = Path(os.path.expanduser(value))
    return str(path if path.is_absolute() else PROJECT_ROOT / path)


def resolve_paths(paths: dict[str, Any]) -> dict[str, Any]:
    """Every path of a `paths` block made absolute; an empty one (null) stays empty."""
    return {k: resolve_path(v) if v else v for k, v in paths.items()}


def deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """`base` with `overrides` laid over it: nested mappings are merged key by key, any other value is replaced.
    Neither argument is changed."""
    out = copy.deepcopy(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def with_overrides(settings: Settings, overrides: dict[str, Any]) -> Settings:
    """The settings of one app: `settings` with the app's own values laid over it (paths are resolved like the base's)."""
    data = deep_merge(settings.to_dict(), overrides)
    if "paths" in overrides:
        data["paths"] = {**settings.paths.to_dict(), **resolve_paths(overrides["paths"])}
    return Settings(data)


def load_settings(path: str | None = None) -> Settings:
    """settings.yaml. Read again whenever the file has changed, so a long-running server needs no restart after an edit."""
    cfg_path = Path(path or os.environ.get("METAADS_SETTINGS") or PROJECT_ROOT / "config" / "settings.yaml")
    return _read_settings(str(cfg_path), cfg_path.stat().st_mtime_ns)


@lru_cache(maxsize=4)
def _read_settings(path: str, modified: int) -> Settings:
    data = yaml.safe_load(Path(path).read_text())
    data["paths"] = resolve_paths(data["paths"])
    return Settings(data)


def _read_yaml(path: str) -> dict[str, Any]:
    """A YAML file, read again whenever it has changed."""
    return _read_yaml_at(path, Path(path).stat().st_mtime_ns)


@lru_cache(maxsize=8)
def _read_yaml_at(path: str, modified: int) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text())


def load_product(settings: Settings | None = None) -> dict[str, Any]:
    """The app's product file (settings.product_file, config/product.yaml unless an app overrides it): what the poster
    demo shows (poster planner) and the brief for writing hooks."""
    return _read_yaml(resolve_path((settings or load_settings()).product_file))


def load_env_file(path: str | None = None) -> int:
    """Load KEY=VALUE lines from the project's .env (or METAADS_ENV_FILE) without overriding real env vars.

    Hermes gives stdio MCP servers a filtered environment, so the server reads the keys from .env itself
    instead of having secrets copied into Hermes's config.yaml. Returns how many variables were set.
    """
    path = path or os.environ.get("METAADS_ENV_FILE") or str(PROJECT_ROOT / ".env")
    if not path or not Path(path).is_file():
        return 0
    loaded = 0
    for raw_line in Path(path).read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = re.split(r"\s+#", value, maxsplit=1)[0]          # inline comment: KEY=value  # note
        key, value = key.strip(), value.strip().strip("'\"")
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Environment variable {name} is not set")
    return value
