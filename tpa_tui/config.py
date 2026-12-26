"""Load and check catalog.toml, the list of everything the installer runs and installs."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

CATALOG_FILE = "catalog.toml"

# "{name}" placeholders; "${...}" (dpkg-query formats) is not a placeholder.
PLACEHOLDER = re.compile(r"(?<!\$)\{(\w+)\}")

# Every command the installer needs, with the placeholders it may use.
COMMAND_PLACEHOLDERS: dict[str, frozenset[str]] = {
    "update": frozenset(),
    "install": frozenset({"packages"}),
    "list_installed": frozenset({"packages"}),
    "available": frozenset({"package"}),
    "architecture": frozenset(),
    "git_clone": frozenset({"url", "dest"}),
    "git_pull": frozenset(),
    "git_head": frozenset(),
    "venv_create": frozenset({"system_site", "venv"}),
    "venv_system_site": frozenset(),
    "pip_upgrade": frozenset({"python"}),
    "pip_install": frozenset({"python", "requirements"}),
}
VSCODE_PLACEHOLDERS = frozenset({"arch"})
# Argument lists inserted into other commands; these may be empty.
OPTIONAL_ARG_COMMANDS = frozenset({"venv_system_site"})

Command = tuple[str, ...]


class CatalogError(ValueError):
    """catalog.toml is missing something or has a typo."""


@dataclass(frozen=True)
class Repository:
    name: str
    url: str
    kind: str
    description: str
    requirements: tuple[str, ...] = ()
    apt_packages: tuple[str, ...] = ()
    setup_commands: tuple[Command, ...] = ()
    # Folder, relative to the repo, that setup_commands run in.
    setup_cwd: str = ""
    # Let the repo's venv import Python packages installed with apt (for example RPi.GPIO).
    system_site_packages: bool = False
    # Part of the camp setup. Every other project is installed on request.
    camp: bool = False


@dataclass(frozen=True)
class Selection:
    """One install: which projects, and whether to include their dependencies and the editors."""

    repos: tuple[Repository, ...]
    dependencies: bool = True
    editors: bool = True


@dataclass(frozen=True)
class Platform:
    name: str
    description: str
    requires: tuple[str, ...]
    installed_status: str


@dataclass(frozen=True)
class VSCode:
    package: str
    architectures: tuple[str, ...]
    setup: tuple[Command, ...]


@dataclass(frozen=True)
class Catalog:
    workspace: str
    platform: Platform
    commands: dict[str, Command]
    base_packages: tuple[str, ...]
    editor_packages: tuple[str, ...]
    vscode: VSCode
    repositories: tuple[Repository, ...]


def expand(template: Command, values: dict[str, Any]) -> Command:
    """Fill placeholders. A whole-argument placeholder with a list value becomes that many arguments."""
    result: list[str] = []
    for arg in template:
        whole = PLACEHOLDER.fullmatch(arg)
        if whole and isinstance(values.get(whole[1]), (list, tuple)):
            result.extend(str(item) for item in values[whole[1]])
        else:
            result.append(PLACEHOLDER.sub(lambda match: str(values[match[1]]), arg))
    return tuple(result)


# --- Validation helpers -----------------------------------------------------


def _table(data: dict[str, Any], key: str, where: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise CatalogError(f"{where}: missing [{key}] section.")
    return value


def _check_keys(table: dict[str, Any], where: str, required: set[str], optional: set[str] = frozenset()) -> None:
    missing = required - table.keys()
    if missing:
        raise CatalogError(f"{where}: missing {', '.join(sorted(missing))}.")
    unknown = table.keys() - required - optional
    if unknown:
        raise CatalogError(f"{where}: unknown key {', '.join(sorted(unknown))} (typo?).")


def _string(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise CatalogError(f"{where}: expected a non-empty string, got {value!r}.")
    return value


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CatalogError(f"{where}: expected a list of strings, got {value!r}.")
    return tuple(value)


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise CatalogError(f"{where}: expected true or false, got {value!r}.")
    return value


def _command(value: Any, where: str, allowed: frozenset[str], allow_empty: bool = False) -> Command:
    command = _strings(value, where)
    if not command and not allow_empty:
        raise CatalogError(f"{where}: command is empty.")
    used = {name for arg in command for name in PLACEHOLDER.findall(arg)}
    unknown = used - allowed
    if unknown:
        hint = f"allowed: {', '.join(sorted(allowed))}" if allowed else "this command takes no placeholders"
        raise CatalogError(f"{where}: unknown placeholder {', '.join(sorted(unknown))} ({hint}).")
    return command


def _commands(value: Any, where: str, allowed: frozenset[str] = frozenset()) -> tuple[Command, ...]:
    if not isinstance(value, list):
        raise CatalogError(f"{where}: expected a list of commands, got {value!r}.")
    return tuple(_command(item, f"{where}[{index}]", allowed) for index, item in enumerate(value))


# --- Sections ---------------------------------------------------------------


def _platform(data: dict[str, Any]) -> Platform:
    table = _table(data, "platform", "catalog")
    _check_keys(table, "[platform]", {"name", "description", "requires", "installed_status"})
    return Platform(
        name=_string(table["name"], "platform.name"),
        description=_string(table["description"], "platform.description"),
        requires=_strings(table["requires"], "platform.requires"),
        installed_status=_string(table["installed_status"], "platform.installed_status"),
    )


def _command_table(data: dict[str, Any]) -> dict[str, Command]:
    table = _table(data, "commands", "catalog")
    _check_keys(table, "[commands]", set(COMMAND_PLACEHOLDERS))
    return {
        name: _command(table[name], f"commands.{name}", allowed, allow_empty=name in OPTIONAL_ARG_COMMANDS)
        for name, allowed in COMMAND_PLACEHOLDERS.items()
    }


def _vscode(data: dict[str, Any]) -> VSCode:
    table = _table(data, "vscode", "catalog")
    _check_keys(table, "[vscode]", {"package", "architectures", "setup"})
    return VSCode(
        package=_string(table["package"], "vscode.package"),
        architectures=_strings(table["architectures"], "vscode.architectures"),
        setup=_commands(table["setup"], "vscode.setup", VSCODE_PLACEHOLDERS),
    )


REPOSITORY_OPTIONAL_KEYS = {
    "requirements",
    "apt_packages",
    "setup_commands",
    "setup_cwd",
    "system_site_packages",
    "camp",
}


def _repositories(data: dict[str, Any]) -> tuple[Repository, ...]:
    entries = data.get("repository")
    if not isinstance(entries, list) or not entries:
        raise CatalogError("catalog: no [[repository]] entries.")
    repos: list[Repository] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        name = entry.get("name", f"#{index + 1}") if isinstance(entry, dict) else f"#{index + 1}"
        where = f"[[repository]] {name}"
        if not isinstance(entry, dict):
            raise CatalogError(f"{where}: expected a table.")
        _check_keys(entry, where, {"name", "url", "kind", "description"}, REPOSITORY_OPTIONAL_KEYS)
        if name in seen:
            raise CatalogError(f"{where}: name is listed twice.")
        seen.add(name)
        repos.append(
            Repository(
                name=_string(entry["name"], f"{where} name"),
                url=_string(entry["url"], f"{where} url"),
                kind=_string(entry["kind"], f"{where} kind"),
                description=_string(entry["description"], f"{where} description"),
                requirements=_strings(entry.get("requirements", []), f"{where} requirements"),
                apt_packages=_strings(entry.get("apt_packages", []), f"{where} apt_packages"),
                setup_commands=_commands(entry.get("setup_commands", []), f"{where} setup_commands"),
                setup_cwd=entry.get("setup_cwd", "") and _string(entry["setup_cwd"], f"{where} setup_cwd"),
                system_site_packages=_bool(
                    entry.get("system_site_packages", False), f"{where} system_site_packages"
                ),
                camp=_bool(entry.get("camp", False), f"{where} camp"),
            )
        )
    if not any(repo.camp for repo in repos):
        raise CatalogError("[[repository]]: mark at least one project with camp = true.")
    return tuple(repos)


def parse_catalog(text: str, source: str = CATALOG_FILE) -> Catalog:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise CatalogError(f"{source}: {error}") from None
    try:
        _check_keys(
            data,
            "top level",
            {"workspace", "platform", "commands", "packages", "vscode", "repository"},
        )
        packages = _table(data, "packages", source)
        _check_keys(packages, "[packages]", {"base", "editors"})
        return Catalog(
            workspace=_string(data["workspace"], "workspace"),
            platform=_platform(data),
            commands=_command_table(data),
            base_packages=_strings(packages["base"], "packages.base"),
            editor_packages=_strings(packages["editors"], "packages.editors"),
            vscode=_vscode(data),
            repositories=_repositories(data),
        )
    except CatalogError as error:
        raise CatalogError(f"{source}: {error}") from None


def load_catalog() -> Catalog:
    # importlib.resources also reads the file from inside tpa.pyz.
    return parse_catalog(files(__package__).joinpath(CATALOG_FILE).read_text(encoding="utf-8"))


CATALOG = load_catalog()

WORKSPACE_NAME = CATALOG.workspace
PLATFORM = CATALOG.platform
VSCODE = CATALOG.vscode
BASE_APT_PACKAGES = CATALOG.base_packages
EDITOR_APT_PACKAGES = CATALOG.editor_packages
REPOSITORIES = CATALOG.repositories
CAMP_REPOSITORIES = tuple(repo for repo in REPOSITORIES if repo.camp)
OTHER_REPOSITORIES = tuple(repo for repo in REPOSITORIES if not repo.camp)


def find_repositories(names: Iterable[str]) -> tuple[Repository, ...]:
    """Look up projects by name, ignoring case. Raises ValueError listing the valid names."""
    by_name = {repo.name.lower(): repo for repo in REPOSITORIES}
    found: dict[str, Repository] = {}
    for name in names:
        repo = by_name.get(name.lower())
        if repo is None:
            raise ValueError(f"Unknown project {name!r}; choose from {', '.join(repo.name for repo in REPOSITORIES)}.")
        found[repo.name] = repo
    return tuple(found.values())


def command(name: str, **values: Any) -> Command:
    """The named command from catalog.toml with its placeholders filled in."""
    return expand(CATALOG.commands[name], values)
