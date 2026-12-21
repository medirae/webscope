"""Layered settings.

Precedence for every setting, highest first:

    1. CLI flag            (only when actually given)
    2. environment variable (WEBSCOPE_*)
    3. config file          (TOML)
    4. built-in default

`resolve_settings()` is independent of click: pass it the flags that were given
(unset ones as None) and it returns an immutable `Settings` that also records
which layer each value came from (shown by `webscope config`).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from . import katana
from .errors import ConfigError, ValidationError

APP = "webscope"

CONFIG_TEMPLATE = """\
# webscope configuration. Precedence: CLI flag > env var > this file > default.
# Everything is optional; uncomment what you want to change.

# data_dir    = "~/.local/share/webscope"       # env: WEBSCOPE_DATA_DIR  flag: --data-dir
# db_path     = "<data_dir>/webscope.db"        # env: WEBSCOPE_DB        flag: --db
# crawls_dir  = "<data_dir>/crawls"             # env: WEBSCOPE_CRAWLS_DIR
# katana_bin  = "katana"                        # env: WEBSCOPE_KATANA_BIN flag: --katana-bin

# Default katana flags for every crawl (merged over webscope's built-ins:
# -silent, -d 5, -rl 10). true = bare flag, string/number = flag value,
# false = remove the flag. Per-website flags (`crawl --save-args`) and flags
# given on the command line win over these.
# [katana]
# "-d" = 8
# "-rl" = 5
# "-jc" = true
# "-silent" = false
"""


def default_config_path(env: Mapping[str, str]) -> Path:
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP / "config.toml"


def default_data_dir(env: Mapping[str, str]) -> Path:
    base = env.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP


def _path(value: Any) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(value)))).absolute()


def _str(value: Any) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError("must not be empty")
    return text


def _katana_defaults(value: Any) -> dict[str, bool | str]:
    try:
        return katana.normalize_args(value)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc


@dataclass(frozen=True)
class Spec:
    name: str  # Settings attribute == cli kwarg name
    parse: Callable[[Any], Any]
    default: Callable[[Mapping[str, Any], Mapping[str, str]], Any]  # (resolved so far, env)
    env: str | None  # env var name, None = not settable via env
    file_key: str | None  # key in the config file, None = not settable there


# Order matters: later defaults may depend on earlier resolved values.
SPECS: tuple[Spec, ...] = (
    Spec("config_path", _path, lambda r, e: default_config_path(e), "WEBSCOPE_CONFIG", None),
    Spec("data_dir", _path, lambda r, e: default_data_dir(e), "WEBSCOPE_DATA_DIR", "data_dir"),
    Spec("db_path", _path, lambda r, e: r["data_dir"] / "webscope.db", "WEBSCOPE_DB", "db_path"),
    Spec("crawls_dir", _path, lambda r, e: r["data_dir"] / "crawls", "WEBSCOPE_CRAWLS_DIR", "crawls_dir"),
    Spec("katana_bin", _str, lambda r, e: "katana", "WEBSCOPE_KATANA_BIN", "katana_bin"),
    Spec("katana_defaults", _katana_defaults, lambda r, e: {}, None, "katana"),
)
_FILE_KEYS = {s.file_key for s in SPECS if s.file_key}


@dataclass(frozen=True)
class Settings:
    config_path: Path
    data_dir: Path
    db_path: Path
    crawls_dir: Path
    katana_bin: str
    katana_defaults: dict[str, bool | str]
    config_file_exists: bool = False
    sources: dict[str, str] = field(default_factory=dict)  # setting name -> cli|env|file|default


def load_config_file(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    unknown = set(data) - _FILE_KEYS
    if unknown:
        raise ConfigError(
            f"{path}: unknown key(s) {', '.join(sorted(unknown))}; allowed: {', '.join(sorted(_FILE_KEYS))}"
        )
    return data


def resolve_settings(
    cli: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    file_values: Mapping[str, Any] | None = None,
) -> Settings:
    """Resolve every setting. `file_values` lets tests bypass the filesystem."""
    cli = {k: v for k, v in (cli or {}).items() if v is not None}
    env = os.environ if env is None else env
    resolved: dict[str, Any] = {}
    sources: dict[str, str] = {}
    file_data: Mapping[str, Any] = {}
    config_exists = False

    for spec in SPECS:
        if spec.name == "data_dir":  # config_path is known now; read the file once
            if file_values is not None:
                file_data, config_exists = file_values, False
            else:
                config_exists = resolved["config_path"].is_file()
                file_data = load_config_file(resolved["config_path"]) if config_exists else {}

        raw: Any
        if spec.name in cli:
            raw, layer = cli[spec.name], "cli"
        elif spec.env and env.get(spec.env, "") != "":
            raw, layer = env[spec.env], "env"
        elif spec.file_key and spec.file_key in file_data:
            raw, layer = file_data[spec.file_key], "file"
        else:
            resolved[spec.name] = spec.default(resolved, env)
            sources[spec.name] = "default"
            continue
        try:
            resolved[spec.name] = spec.parse(raw)
        except ValueError as exc:
            where = {"cli": "flag", "env": f"env {spec.env}", "file": f"config key {spec.file_key!r}"}[layer]
            raise ConfigError(f"invalid {spec.name} from {where}: {exc}") from exc
        sources[spec.name] = layer

    return Settings(config_file_exists=config_exists, sources=sources, **resolved)
