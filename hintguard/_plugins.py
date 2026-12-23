"""Rule plugins: site-specific deny rules that run inside hintguard, next to its own rules and nah's.

A plugin is an installed package registered under the entry point group `hintguard.rules`, e.g.

    [project.entry-points."hintguard.rules"]
    mysite = "mysite_rules"

The module the entry point names may define any of:

- `RULES`: {rule name: fn(tree root) -> bool}, checked on every shell command, like hintguard's own;
- `REPO_RULES`: {rule name: fn(tree root, cwd) -> bool}, checked when the working directory is known;
- `FILE_RULES`: {rule name: fn(path, text written) -> bool}, checked on every file a tool call writes
  (Write, Edit, MultiEdit, NotebookEdit, Codex's apply_patch);
- `NESTED_SCRIPTS`: [fn(command node) -> iterable of scripts]: scripts a command hands to another shell
  (a site's remote-shell runner); every rule, hintguard's and the plugins', then also checks inside them;

and ships a `hints.toml` beside it, one hint per rule in hintguard's format. It may ship a `guides.toml`
too: documents to read before writing some files, in any repository (see _guides). Plugins only add denies: a
command is allowed when no rule, of hintguard, nah or any plugin, denies it. A plugin that fails to load,
or a rule that raises, is reported on stderr and skipped, as hintguard does when nah fails.
"""
from __future__ import annotations

import sys
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cache
from importlib.metadata import entry_points
from importlib.resources import files
from types import ModuleType
from typing import Any

GROUP = "hintguard.rules"


@dataclass(frozen=True)
class Plugin:
    name: str
    module: str
    rules: dict[str, Callable[[Any], bool]] = field(default_factory=dict)
    repo_rules: dict[str, Callable[[Any, str], bool]] = field(default_factory=dict)
    file_rules: dict[str, Callable[[str, str], bool]] = field(default_factory=dict)
    nested: tuple[Callable[[Any], Iterable[str]], ...] = ()
    hints: dict[str, dict[str, str]] = field(default_factory=dict)
    guides: str | None = None  # the path of its guides.toml


def from_module(name: str, mod: ModuleType) -> Plugin:
    """The plugin a loaded module defines; its hints.toml is read from the module's package."""
    hints: dict[str, dict[str, str]] = {}
    package = mod.__package__ or mod.__name__
    guides = None
    try:
        resource = files(package).joinpath("hints.toml")
        if resource.is_file():
            hints = tomllib.loads(resource.read_text())
        listing = files(package).joinpath("guides.toml")
        guides = str(listing) if listing.is_file() else None
    except (ModuleNotFoundError, TypeError):
        pass
    return Plugin(name, mod.__name__, dict(getattr(mod, "RULES", {})), dict(getattr(mod, "REPO_RULES", {})),
                  dict(getattr(mod, "FILE_RULES", {})), tuple(getattr(mod, "NESTED_SCRIPTS", ())), hints,
                  guides)


def warn(message: str) -> None:
    print(f"hintguard: {message}", file=sys.stderr)


@cache
def plugins() -> tuple[Plugin, ...]:
    """Every installed plugin, by entry point name; one that fails to load is reported and left out."""
    found = []
    for ep in sorted(entry_points(group=GROUP), key=lambda e: e.name):
        try:
            mod = ep.load()
        except Exception as e:  # noqa: BLE001 - any failure of foreign code: report, keep guarding
            warn(f"plugin {ep.name} ({ep.value}) not loaded: {type(e).__name__}: {e}")
            continue
        found.append(from_module(ep.name, mod))
    return tuple(found)


def safe(rule: str, fn: Callable[..., Any], *args: Any) -> Any:
    """fn(*args), or None (reported) when the plugin's code raises."""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        warn(f"plugin rule {rule} failed: {type(e).__name__}: {e}")
        return None


def listed(extract: Callable[[Any], Iterable[str]], node: Any) -> list[str]:
    """A NESTED_SCRIPTS function's scripts as a list (so a generator's failure is caught by safe)."""
    return [str(script) for script in extract(node)]
