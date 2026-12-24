from __future__ import annotations

import argparse
import dataclasses
import hashlib
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import (
    ALL_REPOSITORIES,
    BASE_APT_PACKAGES,
    DEFAULT_RUN_MODE,
    EDITOR_APT_PACKAGES,
    OPTIONAL_REPOSITORIES,
    PLATFORM,
    REPOSITORIES,
    RUN_MODES,
    VSCODE,
    WORKSPACE_NAME,
    Repository,
    RunMode,
    command,
    expand,
)

Logger = Callable[[str], None]

# Parallel git operations; network-bound, so a few at once is a big win on a Pi.
GIT_JOBS = 4
# Written inside each repo's .git directory after a successful dependency setup.
DEPS_STAMP = "tpa-setup-deps"
# Dependency manifests read by setup commands, hashed into the stamp so that
# uncommitted edits to them still trigger a rebuild.
SETUP_MANIFESTS = ("pom.xml", "Cargo.toml", "Cargo.lock")

COMMAND_ENV = {
    # Never block on a username/password prompt the TUI cannot show.
    "GIT_TERMINAL_PROMPT": "0",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
}


def default_workspace() -> Path:
    return Path.home() / WORKSPACE_NAME


def resolve_mode(
    name: str | None = None,
    include_heavy: bool = False,
    include_optional: bool = False,
    skip_editors: bool = False,
    include_editors: bool = False,
) -> RunMode:
    """Look up a run mode by name (or $TPA_MODE) and apply CLI overrides on top."""
    name = name or os.environ.get("TPA_MODE") or DEFAULT_RUN_MODE
    if name not in RUN_MODES:
        raise ValueError(f"Unknown run mode {name!r}; choose from {', '.join(RUN_MODES)}.")
    if include_editors and skip_editors:
        raise ValueError("--include-editors and --skip-editors cannot be used together.")
    mode = RUN_MODES[name]
    if include_editors:
        mode = dataclasses.replace(mode, editors=True)
    if include_heavy:
        mode = dataclasses.replace(mode, include_heavy=True)
    if include_optional:
        mode = dataclasses.replace(mode, include_optional=True)
    if skip_editors:
        mode = dataclasses.replace(mode, editors=False)
    return mode


class SetupIncomplete(Exception):
    """Raised after a run that kept going past per-repo failures."""

    def __init__(self, failed: list[str]) -> None:
        super().__init__(f"problems in {', '.join(failed)}")
        self.failed = failed


def raise_if_failed(failed: list[str]) -> None:
    if failed:
        raise SetupIncomplete(failed)


class Runner:
    def __init__(self, dry_run: bool = False, log: Logger = print) -> None:
        self.dry_run = dry_run
        self.log = log
        # `apt-get update` is slow; run it at most once per session unless a new
        # apt source is added.
        self.apt_updated = False

    def child(self, prefix: str) -> Runner:
        """A runner whose output lines are prefixed, for use from parallel jobs."""
        return Runner(dry_run=self.dry_run, log=lambda line: self.log(f"{prefix}{line}"))

    def run(self, command: Iterable[str], cwd: Path | None = None, check: bool = True) -> int:
        command = tuple(command)
        rendered = " ".join(command)
        if cwd:
            self.log(f"$ cd {cwd} && {rendered}")
        else:
            self.log(f"$ {rendered}")
        if self.dry_run:
            return 0

        # Output is piped and the TUI owns the terminal, so sudo must never
        # prompt here. -n makes it fail fast if the cached login has expired.
        if command[:1] == ("sudo",) and command[1:2] != ("-n",):
            command = ("sudo", "-n", *command[1:])
        process = subprocess.Popen(
            command,
            cwd=str(cwd) if cwd else None,
            env={**os.environ, **COMMAND_ENV},
            stdin=subprocess.DEVNULL,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert process.stdout is not None
        for line in process.stdout:
            self.log(line.rstrip())
        code = process.wait()
        if check and code != 0:
            raise subprocess.CalledProcessError(code, command)
        return code


def has_command(name: str) -> bool:
    return shutil.which(name) is not None


def sudo_needed() -> bool:
    return apt_available() and os.geteuid() != 0


def sudo_cached() -> bool:
    """True when sudo will not ask for a password right now."""
    return subprocess.run(("sudo", "-n", "true"), capture_output=True).returncode == 0


def authenticate_sudo() -> bool:
    """Ask for the sudo password once, on the real terminal.

    Must run while this process owns the terminal (before the TUI starts, or
    inside App.suspend()). Later `sudo -n` calls then use sudo's credential
    cache instead of prompting in the middle of an install.
    """
    if not sudo_needed() or sudo_cached():
        return True
    print("Administrator access is needed to install packages. Enter your password for sudo.")
    return subprocess.run(("sudo", "-v")).returncode == 0


class SudoKeepAlive:
    """Refresh sudo's credential cache so long installs never re-prompt."""

    def __init__(self, interval: float = 60.0) -> None:
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            subprocess.run(("sudo", "-n", "-v"), capture_output=True)

    def start(self) -> SudoKeepAlive:
        if sudo_needed():
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def __enter__(self) -> SudoKeepAlive:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def apt_available() -> bool:
    return all(has_command(name) for name in PLATFORM.requires)


def installed_apt_packages(packages: Iterable[str]) -> set[str]:
    """Return the subset of packages reported as installed, in one call."""
    result = subprocess.run(
        command("list_installed", packages=tuple(packages)),
        capture_output=True,
        text=True,
    )
    installed: set[str] = set()
    for line in result.stdout.splitlines():
        name, _, status = line.partition(" ")
        if status.startswith(PLATFORM.installed_status):
            installed.add(name)
    return installed


def apt_package_available(package: str) -> bool:
    result = subprocess.run(
        command("available", package=package),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def apt_update(runner: Runner) -> None:
    if runner.apt_updated:
        return
    runner.run(command("update"))
    runner.apt_updated = True


def install_apt_packages(runner: Runner, packages: Iterable[str], refresh: bool = False) -> None:
    """Install apt packages.

    By default only packages that are not installed yet are touched, so a
    machine that is already set up never waits on `apt-get update`. With
    refresh=True every package is passed to apt, which also upgrades them.
    """
    packages = tuple(dict.fromkeys(packages))
    if not packages:
        return
    if not apt_available():
        runner.log("Skipping apt packages: this machine does not have sudo + apt-get.")
        runner.log(f"Needed packages: {', '.join(packages)}")
        return

    if not refresh:
        installed = installed_apt_packages(packages)
        missing = tuple(package for package in packages if package not in installed)
        if not missing:
            runner.log(f"Apt packages already installed: {', '.join(packages)}")
            return
        runner.log(f"Missing apt packages: {', '.join(missing)}")
        packages = missing

    apt_update(runner)
    available: list[str] = []
    for package in packages:
        if apt_package_available(package):
            available.append(package)
        else:
            runner.log(f"Package not found in apt repositories: {package}")
    if available:
        runner.run(command("install", packages=available))


def maybe_install_vscode_repo(runner: Runner) -> None:
    if not apt_available():
        return
    if VSCODE.package in installed_apt_packages((VSCODE.package,)):
        return
    # Raspberry Pi OS ships `code` in its own archive; make sure the package
    # lists are current before deciding the Microsoft repository is needed.
    apt_update(runner)
    if apt_package_available(VSCODE.package):
        return
    arch = subprocess.check_output(command("architecture"), text=True).strip()
    if arch not in VSCODE.architectures:
        runner.log(f"Skipping VS Code repository setup for unsupported architecture: {arch}")
        return
    for step in VSCODE.setup:
        runner.run(expand(step, {"arch": arch}))
    # The new source needs its own package list.
    runner.apt_updated = False


def selected_repositories(include_optional: bool = False) -> tuple[Repository, ...]:
    return ALL_REPOSITORIES if include_optional else REPOSITORIES


def sync_repository(runner: Runner, repo: Repository, workspace: Path, shallow: bool = False) -> bool:
    destination = workspace / repo.name
    try:
        if (destination / ".git").exists():
            runner.run(command("git_pull"), cwd=destination)
        elif destination.exists():
            runner.log(f"Skipping {repo.name}: {destination} exists but is not a git repository.")
        else:
            depth = command("git_shallow") if shallow else ()
            runner.run(command("git_clone", shallow=depth, url=repo.url, dest=destination))
    except (subprocess.CalledProcessError, OSError) as error:
        runner.log(f"Could not update {repo.name}: {error}")
        return False
    return True


def clone_or_update_repositories(
    runner: Runner,
    workspace: Path = default_workspace(),
    include_optional: bool = False,
    shallow: bool = False,
) -> list[str]:
    """Clone or pull every selected repository in parallel.

    A failing repository (for example local edits that block a fast-forward)
    is reported but does not stop the others. Returns the names that failed.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    if not has_command("git"):
        runner.log("git is missing; installing it first.")
        install_apt_packages(runner, ("git",))
    repos = selected_repositories(include_optional)
    with ThreadPoolExecutor(max_workers=GIT_JOBS) as pool:
        results = list(
            pool.map(
                lambda repo: sync_repository(runner.child(f"[{repo.name}] "), repo, workspace, shallow),
                repos,
            )
        )
    return [repo.name for repo, ok in zip(repos, results) if not ok]


def setup_command_cwd(repo: Repository, repo_dir: Path) -> Path:
    return repo_dir / repo.setup_cwd if repo.setup_cwd else repo_dir


def dependency_inputs(repo: Repository, repo_dir: Path) -> list[Path]:
    """Files whose contents decide what a repo's dependency setup installs."""
    paths = [repo_dir / requirement for requirement in repo.requirements]
    if repo.setup_commands:
        paths.extend(setup_command_cwd(repo, repo_dir) / name for name in SETUP_MANIFESTS)
    return list(dict.fromkeys(paths))


def deps_fingerprint(repo: Repository, repo_dir: Path) -> str | None:
    """Identify the repo commit, catalog entry, and manifest contents dependencies were set up for."""
    try:
        head = subprocess.run(
            command("git_head"),
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    # Extra settings are added only when set, so existing stamps stay valid.
    digest = hashlib.sha1(repr((repo.requirements, repo.setup_commands)).encode())
    if repo.system_site_packages:
        digest.update(b"system_site_packages")
    for path in dependency_inputs(repo, repo_dir):
        digest.update(str(path.relative_to(repo_dir)).encode())
        digest.update(path.read_bytes() if path.is_file() else b"<missing>")
    return f"{head} {digest.hexdigest()[:12]}"


def venv_uses_system_site(venv: Path) -> bool:
    """Read include-system-site-packages from a venv's pyvenv.cfg."""
    try:
        lines = (venv / "pyvenv.cfg").read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "include-system-site-packages":
            return value.strip().lower() == "true"
    return False


def install_python_requirements(runner: Runner, repo: Repository, repo_dir: Path, force: bool = False) -> None:
    if not repo.requirements:
        return
    venv = repo_dir / ".venv"
    python = venv / "bin" / "python"
    created = not python.exists()
    system_site = command("venv_system_site") if repo.system_site_packages else ()
    if created:
        runner.run(command("venv_create", system_site=system_site, venv=venv))
    elif venv_uses_system_site(venv) != repo.system_site_packages:
        # Rerunning venv on an existing one only rewrites pyvenv.cfg; installed packages stay.
        runner.log(f"{repo.name}: updating .venv system site packages to {repo.system_site_packages}.")
        runner.run(command("venv_create", system_site=system_site, venv=venv))
    if created or force:
        runner.run(command("pip_upgrade", python=python))
    for requirement in repo.requirements:
        req_path = repo_dir / requirement
        if req_path.exists():
            runner.run(command("pip_install", python=python, requirements=req_path))
        else:
            runner.log(f"Missing requirements file for {repo.name}: {requirement}")


def run_repo_setup_commands(runner: Runner, repo: Repository, repo_dir: Path) -> bool:
    """Run the repo's setup commands. Returns False if any had to be skipped."""
    complete = True
    for setup in repo.setup_commands:
        if not has_command(setup[0]):
            runner.log(f"Skipping {repo.name} setup command: {setup[0]} is not installed.")
            complete = False
            continue
        runner.run(setup, cwd=setup_command_cwd(repo, repo_dir))
    return complete


def install_repo_dependencies(runner: Runner, repo: Repository, repo_dir: Path, force: bool = False) -> None:
    if not repo.requirements and not repo.setup_commands:
        return
    fingerprint = deps_fingerprint(repo, repo_dir)
    stamp = repo_dir / ".git" / DEPS_STAMP
    venv_ready = not repo.requirements or (repo_dir / ".venv" / "bin" / "python").exists()
    if not force and fingerprint and venv_ready and stamp.exists() and stamp.read_text() == fingerprint:
        runner.log(f"{repo.name}: dependencies up to date (repo unchanged since last setup).")
        return
    if not runner.dry_run:
        # A half-finished rebuild must not be mistaken for the last good setup.
        stamp.unlink(missing_ok=True)
    install_python_requirements(runner, repo, repo_dir, force=force)
    complete = run_repo_setup_commands(runner, repo, repo_dir)
    if fingerprint and complete and not runner.dry_run:
        stamp.write_text(fingerprint)


def install_system_packages(runner: Runner, mode: RunMode) -> None:
    packages: list[str] = list(BASE_APT_PACKAGES)
    for repo in selected_repositories(mode.include_optional):
        if mode.include_heavy or not repo.heavy:
            packages.extend(repo.apt_packages)
    install_apt_packages(runner, packages, refresh=mode.refresh_apt)
    if mode.editors:
        maybe_install_vscode_repo(runner)
        install_apt_packages(runner, EDITOR_APT_PACKAGES, refresh=mode.refresh_apt)


def install_project_dependencies(
    runner: Runner,
    workspace: Path = default_workspace(),
    mode: RunMode = RUN_MODES[DEFAULT_RUN_MODE],
) -> list[str]:
    """Set up each downloaded repo's Python/Java/Rust dependencies. Returns names that failed."""
    failed: list[str] = []
    for repo in selected_repositories(mode.include_optional):
        if not repo.requirements and not repo.setup_commands:
            continue
        if repo.heavy and not mode.include_heavy:
            runner.log(f"Skipping heavier dependency setup for {repo.name}.")
            continue
        repo_dir = workspace / repo.name
        if not repo_dir.exists():
            runner.log(f"Skipping dependency setup for {repo.name}: repository is not downloaded yet.")
            continue
        try:
            install_repo_dependencies(runner, repo, repo_dir, force=mode.force_deps)
        except (subprocess.CalledProcessError, OSError) as error:
            runner.log(f"Dependency setup failed for {repo.name}: {error}")
            failed.append(repo.name)
    return failed


def install_dependencies(
    runner: Runner,
    workspace: Path = default_workspace(),
    mode: RunMode = RUN_MODES[DEFAULT_RUN_MODE],
) -> list[str]:
    install_system_packages(runner, mode)
    return install_project_dependencies(runner, workspace, mode)


def report_result(runner: Runner, failed: list[str], started: float) -> None:
    elapsed = time.monotonic() - started
    if failed:
        runner.log(f"Finished in {elapsed:.0f}s with problems in: {', '.join(failed)}")
        runner.log("Scroll up for the error output; rerun to retry just the failed steps.")
    else:
        runner.log(f"Finished in {elapsed:.0f}s.")


def install_everything(
    dry_run: bool = False,
    workspace: Path = default_workspace(),
    mode: RunMode = RUN_MODES[DEFAULT_RUN_MODE],
    log: Logger = print,
) -> list[str]:
    started = time.monotonic()
    runner = Runner(dry_run=dry_run, log=log)
    runner.log(f"Run mode: {mode.label} - {mode.description}")
    install_system_packages(runner, mode)
    failed = clone_or_update_repositories(
        runner,
        workspace,
        include_optional=mode.include_optional,
        shallow=mode.shallow_clone,
    )
    failed += install_project_dependencies(runner, workspace, mode)
    report_result(runner, failed, started)
    return failed


def print_plan(
    mode: RunMode = RUN_MODES[DEFAULT_RUN_MODE],
    workspace: Path = default_workspace(),
    log: Logger = print,
) -> None:
    log(f"Run mode: {mode.label} - {mode.description}")
    log(f"Workspace: {workspace}")
    log(f"Target platform: {PLATFORM.description}")
    log("Repositories:")
    for repo in selected_repositories(mode.include_optional):
        marker = "heavy deps skipped" if repo.heavy and not mode.include_heavy else "heavy" if repo.heavy else "standard"
        log(f"  - {repo.name} ({repo.kind}, {marker})")
    if not mode.include_optional:
        log("Optional repositories (not included in this mode):")
        for repo in OPTIONAL_REPOSITORIES:
            log(f"  - {repo.name} ({repo.kind})")
    packages = set(BASE_APT_PACKAGES)
    if mode.editors:
        packages.update(EDITOR_APT_PACKAGES)
    for repo in selected_repositories(mode.include_optional):
        if mode.include_heavy or not repo.heavy:
            packages.update(repo.apt_packages)
    if mode.refresh_apt:
        log("Apt packages (refresh lists and install/upgrade all):")
    else:
        log("Apt packages (only missing ones are installed):")
    log("  " + ", ".join(sorted(packages)))
    if not mode.editors:
        log("Editors: skipped in this mode.")
    log("Project dependencies (rerun only when the repo changed):" if not mode.force_deps else "Project dependencies (always rerun):")
    for repo in selected_repositories(mode.include_optional):
        if (repo.requirements or repo.setup_commands) and (mode.include_heavy or not repo.heavy):
            steps = [*repo.requirements, *(" ".join(setup) for setup in repo.setup_commands)]
            log(f"  - {repo.name}: {', '.join(steps)}")


def run_line_menu(
    dry_run: bool = False,
    workspace: Path = default_workspace(),
    mode: RunMode = RUN_MODES[DEFAULT_RUN_MODE],
) -> int:
    runner = Runner(dry_run=dry_run)
    while True:
        print()
        print("The Pi Academy Setup")
        print(f"Workspace: {workspace}")
        print(f"Run mode: {mode.label} - {mode.description}")
        print("1. Download or update repositories (default)")
        print("2. Install editors")
        print("3. Install dependencies")
        print("4. Install optional + heavy projects")
        print("5. Show install plan")
        print("6. Install / update everything")
        print(f"m. Change run mode ({', '.join(RUN_MODES)})")
        print("q. Quit")
        choice = input("Choose an option [1]: ").strip().lower() or "1"

        if choice in {"q", "quit", "exit"}:
            return 0
        if choice == "m":
            name = input(f"Run mode [{', '.join(RUN_MODES)}]: ").strip().lower()
            if name in RUN_MODES:
                mode = RUN_MODES[name]
            else:
                print(f"Unknown run mode: {name}")
            continue
        if choice == "1":
            failed = clone_or_update_repositories(
                runner, workspace, include_optional=mode.include_optional, shallow=mode.shallow_clone
            )
            return 1 if failed else 0
        if choice == "2":
            maybe_install_vscode_repo(runner)
            install_apt_packages(runner, EDITOR_APT_PACKAGES, refresh=mode.refresh_apt)
            return 0
        if choice == "3":
            failed = install_dependencies(runner, workspace, dataclasses.replace(mode, editors=False))
            return 1 if failed else 0
        if choice == "4":
            full = dataclasses.replace(mode, include_heavy=True, include_optional=True, editors=False)
            failed = clone_or_update_repositories(
                runner, workspace, include_optional=True, shallow=full.shallow_clone
            )
            failed += install_dependencies(runner, workspace, full)
            return 1 if failed else 0
        if choice == "5":
            print_plan(mode=mode, workspace=workspace)
            continue
        if choice == "6":
            failed = install_everything(dry_run=dry_run, workspace=workspace, mode=mode)
            return 1 if failed else 0

        print(f"Unknown option: {choice}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install The Pi Academy coding projects.")
    parser.add_argument("action", choices=("all", "repos", "deps", "plan", "menu"), nargs="?", default="all")
    parser.add_argument(
        "--mode",
        choices=tuple(RUN_MODES),
        help=f"Run mode preset (default: $TPA_MODE or {DEFAULT_RUN_MODE}). "
        + " ".join(f"{mode.name}: {mode.description}" for mode in RUN_MODES.values()),
    )
    parser.add_argument("--workspace", type=Path, default=default_workspace())
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-heavy", action="store_true", help="Install large ML/Rust dependency sets.")
    parser.add_argument("--skip-heavy", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--include-optional", action="store_true", help="Download optional projects such as object detection.")
    parser.add_argument("--include-editors", action="store_true", help="Install VS Code and kid-friendly editors, even in camp mode.")
    parser.add_argument("--skip-editors", action="store_true", help="Skip VS Code and kid-friendly editors.")
    args = parser.parse_args(argv)

    try:
        mode = resolve_mode(
            args.mode, args.include_heavy, args.include_optional, args.skip_editors, args.include_editors
        )
    except ValueError as error:
        parser.error(str(error))
    if args.skip_heavy:
        mode = dataclasses.replace(mode, include_heavy=False)

    runner = Runner(dry_run=args.dry_run)
    needs_sudo = args.action not in ("plan", "repos") or not has_command("git")
    if needs_sudo and not args.dry_run:
        if not authenticate_sudo():
            print("sudo authentication failed.")
            return 1
        with SudoKeepAlive():
            return run_action(args, runner, mode)
    return run_action(args, runner, mode)


def run_action(args: argparse.Namespace, runner: Runner, mode: RunMode) -> int:
    if args.action == "menu":
        return run_line_menu(dry_run=args.dry_run, workspace=args.workspace, mode=mode)
    if args.action == "plan":
        print_plan(mode=mode, workspace=args.workspace)
        return 0
    if args.action == "repos":
        failed = clone_or_update_repositories(
            runner, args.workspace, include_optional=mode.include_optional, shallow=mode.shallow_clone
        )
    elif args.action == "deps":
        failed = install_dependencies(runner, args.workspace, mode)
    else:
        failed = install_everything(dry_run=args.dry_run, workspace=args.workspace, mode=mode)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
