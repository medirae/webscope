"""Thin layer over projectdiscovery/katana flags.

webscope deliberately does NOT wrap katana's options. Flags are kept as a plain
`dict[str, bool | str]` (the shape stored in `websites.katana_args`):

    True   -> bare flag            {"-jc": True}      -> -jc
    "5"    -> flag with a value    {"-d": "5"}        -> -d 5
    False  -> flag removed         {"-rl": False}     -> (nothing)

Layers merge left to right, later wins:
    BUILTIN_DEFAULTS < config file [katana] < website.katana_args < CLI passthrough

Only the few flags webscope needs to find the output again are managed by it.
Verify flag names against `katana -h` for your installed version.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .errors import ValidationError

KatanaArgs = dict[str, bool | str]

# Deliberately small. Override or drop (`"-rl" = false`) in the config file.
BUILTIN_DEFAULTS: KatanaArgs = {"-silent": True, "-d": "5", "-rl": "10"}

# Flags webscope sets itself so that `process` knows where the output is.
MANAGED_FLAGS = frozenset({"-u", "-sr", "-srd", "-o"})

# long name -> short name, so `-depth 3` and `-d 5` can't both end up on the command line
ALIASES = {
    "-depth": "-d",
    "-js-crawl": "-jc",
    "-rate-limit": "-rl",
    "-concurrency": "-c",
    "-parallelism": "-p",
    "-field-scope": "-fs",
    "-crawl-scope": "-cs",
    "-crawl-out-scope": "-cos",
    "-extension-filter": "-ef",
    "-extension-match": "-em",
    "-known-files": "-kf",
    "-crawl-duration": "-ct",
    "-store-response": "-sr",
    "-store-response-dir": "-srd",
    "-output": "-o",
    "-list": "-u",
}

# Repeated occurrences are comma-joined instead of overriding each other.
SLICE_FLAGS = frozenset({"-cs", "-cos", "-ef", "-em"})

_NEGATIVE_NUMBER = re.compile(r"^-\d+(\.\d+)?$")


def canonical_flag(flag: str) -> str:
    flag = "-" + flag.lstrip("-")
    return ALIASES.get(flag, flag)


def _is_flag(token: str) -> bool:
    return token.startswith("-") and len(token) > 1 and not _NEGATIVE_NUMBER.match(token)


def normalize_args(args: Mapping[str, Any] | None) -> KatanaArgs:
    """Validate + canonicalize a flag mapping (used for the db column and the config file)."""
    if args is None:
        return {}
    if not isinstance(args, Mapping):
        raise ValidationError(f"katana args must be a mapping, got {type(args).__name__}")
    out: KatanaArgs = {}
    for key, value in args.items():
        if not isinstance(key, str) or not _is_flag(key.strip()):
            raise ValidationError(f"katana flag must start with '-': {key!r}")
        flag = canonical_flag(key.strip())
        if flag in MANAGED_FLAGS:
            raise ValidationError(f"{flag} is managed by webscope and cannot be set")
        if isinstance(value, bool):
            out[flag] = value
        elif isinstance(value, (list, tuple)):
            out[flag] = ",".join(str(v) for v in value)
        elif isinstance(value, (str, int, float)):
            out[flag] = str(value)
        else:
            raise ValidationError(f"katana flag {flag}: unsupported value {value!r}")
    return out


def parse_tokens(tokens: Iterable[str]) -> KatanaArgs:
    """Parse raw passthrough argv (`-d 8 -jc -cos "logout"`) into a flag mapping."""
    toks = list(tokens)
    out: KatanaArgs = {}
    i = 0
    while i < len(toks):
        tok = toks[i]
        if not _is_flag(tok):
            raise ValidationError(f"unexpected katana argument {tok!r} (a value must follow its flag)")
        flag, has_eq, value = tok.partition("=")
        flag = canonical_flag(flag)
        if has_eq:
            val: bool | str = value
        elif i + 1 < len(toks) and not _is_flag(toks[i + 1]):
            i += 1
            val = toks[i]
        else:
            val = True
        previous = out.get(flag)
        if flag in SLICE_FLAGS and isinstance(previous, str) and isinstance(val, str):
            val = f"{previous},{val}"
        out[flag] = val
        i += 1
    return normalize_args(out)


def merge(*layers: Mapping[str, bool | str]) -> KatanaArgs:
    out: KatanaArgs = {}
    for layer in layers:
        out.update(layer)
    return out


def to_argv(args: Mapping[str, bool | str]) -> list[str]:
    argv: list[str] = []
    for flag, value in args.items():
        if value is False:
            continue
        argv.append(flag)
        if value is not True:
            argv.append(str(value))
    return argv


@dataclass(frozen=True)
class CrawlPlan:
    argv: list[str]
    args: KatanaArgs  # merged user-controllable flags (managed ones excluded)
    crawl_dir: Path
    responses_dir: Path
    urls_file: Path


def build_command(
    *,
    binary: str,
    root_url: str,
    crawl_dir: Path,
    layers: Sequence[Mapping[str, bool | str]] = (),
) -> CrawlPlan:
    """Assemble the katana command line. Layers are merged left to right."""
    args = merge(BUILTIN_DEFAULTS, *layers)
    responses_dir = crawl_dir / "responses"
    urls_file = crawl_dir / "urls.txt"
    argv = [
        binary,
        *to_argv(args),
        "-u", root_url,
        "-sr", "-srd", str(responses_dir),
        "-o", str(urls_file),
    ]  # fmt: skip
    return CrawlPlan(argv, args, crawl_dir, responses_dir, urls_file)
