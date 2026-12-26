from __future__ import annotations

import argparse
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
    BASE_APT_PACKAGES,
    CAMP_REPOSITORIES,
    EDITOR_APT_PACKAGES,
    OTHER_REPOSITORIES,
    PLATFORM,
    VSCODE,
    WORKSPACE_NAME,
    Repository,
    Selection,
    command,
    expand,
    find_repositories,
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


def camp_selection(dependencies: bool = True, editors: bool = True) -> Selection:
    """The camp setup: the camp projects, plus their dependencies and the editors unless skipped."""
    return Selection(CAMP_REPOSITORIES, dependencies, editors)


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


def install_apt_packages(runner: Runner, packages: Iterable[str]) -> None:
    """Install the apt packages that are not installed yet.

    A machine that is already set up never waits on `apt-get update`.
    """
    packages = tuple(dict.fromkeys(packages))
    if not packages:
        return
    if not apt_available():
        runner.log("Skipping apt packages: this machine does not have sudo + apt-get.")
        runner.log(f"Needed packages: {', '.join(packages)}")
        return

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


def sync_repository(runner: Runner, repo: Repository, workspace: Path) -> bool:
    destination = workspace / repo.name
    try:
        if (destination / ".git").exists():
            runner.run(command("git_pull"), cwd=destination)
        elif destination.exists():
            runner.log(f"Skipping {repo.name}: {destination} exists but is not a git repository.")
        else:
            runner.run(command("git_clone", url=repo.url, dest=destination))
    except (subprocess.CalledProcessError, OSError) as error:
        runner.log(f"Could not update {repo.name}: {error}")
        return False
    return True


def clone_or_update_repositories(
    runner: Runner,
    repos: Iterable[Repository],
    workspace: Path = default_workspace(),
) -> list[str]:
    """Shallow-clone or pull the given repositories in parallel.

    A failing repository (for example local edits that block a fast-forward)
    is reported but does not stop the others. Returns the names that failed.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    if not has_command("git"):
        runner.log("git is missing; installing it first.")
        install_apt_packages(runner, ("git",))
    repos = tuple(repos)
    with ThreadPoolExecutor(max_workers=GIT_JOBS) as pool:
        results = list(
            pool.map(
                lambda repo: sync_repository(runner.child(f"[{repo.name}] "), repo, workspace),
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


def install_python_requirements(runner: Runner, repo: Repository, repo_dir: Path) -> None:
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
    if created:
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


def install_repo_dependencies(runner: Runner, repo: Repository, repo_dir: Path) -> None:
    if not repo.requirements and not repo.setup_commands:
        return
    fingerprint = deps_fingerprint(repo, repo_dir)
    stamp = repo_dir / ".git" / DEPS_STAMP
    venv_ready = not repo.requirements or (repo_dir / ".venv" / "bin" / "python").exists()
    if fingerprint and venv_ready and stamp.exists() and stamp.read_text() == fingerprint:
        runner.log(f"{repo.name}: dependencies up to date (repo unchanged since last setup).")
        return
    if not runner.dry_run:
        # A half-finished rebuild must not be mistaken for the last good setup.
        stamp.unlink(missing_ok=True)
    install_python_requirements(runner, repo, repo_dir)
    complete = run_repo_setup_commands(runner, repo, repo_dir)
    if fingerprint and complete and not runner.dry_run:
        stamp.write_text(fingerprint)


def install_system_packages(runner: Runner, selection: Selection) -> None:
    if selection.dependencies:
        packages: list[str] = list(BASE_APT_PACKAGES)
        for repo in selection.repos:
            packages.extend(repo.apt_packages)
        install_apt_packages(runner, packages)
    if selection.editors:
        maybe_install_vscode_repo(runner)
        install_apt_packages(runner, EDITOR_APT_PACKAGES)


def install_project_dependencies(
    runner: Runner,
    repos: Iterable[Repository],
    workspace: Path = default_workspace(),
) -> list[str]:
    """Set up each downloaded repo's Python/Java/Rust dependencies. Returns names that failed."""
    failed: list[str] = []
    for repo in repos:
        if not repo.requirements and not repo.setup_commands:
            continue
        repo_dir = workspace / repo.name
        if not repo_dir.exists():
            runner.log(f"Skipping dependency setup for {repo.name}: repository is not downloaded yet.")
            continue
        try:
            install_repo_dependencies(runner, repo, repo_dir)
        except (subprocess.CalledProcessError, OSError) as error:
            runner.log(f"Dependency setup failed for {repo.name}: {error}")
            failed.append(repo.name)
    return failed


def report_result(runner: Runner, failed: list[str], started: float) -> None:
    elapsed = time.monotonic() - started
    if failed:
        runner.log(f"Finished in {elapsed:.0f}s with problems in: {', '.join(failed)}")
        runner.log("Scroll up for the error output; rerun to retry just the failed steps.")
    else:
        runner.log(f"Finished in {elapsed:.0f}s.")


def yes_no(value: bool) -> str:
    return "yes" if value else "no"


def install_selection(
    selection: Selection,
    dry_run: bool = False,
    workspace: Path = default_workspace(),
    log: Logger = print,
) -> list[str]:
    """Install or update the selected projects, then their dependencies and the editors if asked.

    Returns the names of projects that had problems.
    """
    started = time.monotonic()
    runner = Runner(dry_run=dry_run, log=log)
    names = ", ".join(repo.name for repo in selection.repos) or "no projects"
    runner.log(
        f"Installing: {names} (dependencies: {yes_no(selection.dependencies)}, editors: {yes_no(selection.editors)})"
    )
    install_system_packages(runner, selection)
    failed = clone_or_update_repositories(runner, selection.repos, workspace)
    if selection.dependencies:
        failed += install_project_dependencies(runner, selection.repos, workspace)
    report_result(runner, failed, started)
    return failed


def selection_needs_sudo(selection: Selection) -> bool:
    """True when installing this selection may run apt (or has to install git first)."""
    return selection.dependencies or selection.editors or not has_command("git")


def print_plan(
    selection: Selection | None = None,
    workspace: Path = default_workspace(),
    log: Logger = print,
) -> None:
    selection = selection or camp_selection()
    log(f"Workspace: {workspace}")
    log(f"Target platform: {PLATFORM.description}")
    log("Projects (shallow clones, updated with git pull when already downloaded):")
    for repo in selection.repos:
        log(f"  - {repo.name} ({repo.kind})")
    if selection.dependencies:
        packages = set(BASE_APT_PACKAGES)
        for repo in selection.repos:
            packages.update(repo.apt_packages)
        log("Apt packages (only missing ones are installed):")
        log("  " + ", ".join(sorted(packages)))
    else:
        log("Dependencies: skipped.")
    if selection.editors:
        log("Editors (only missing ones are installed): " + ", ".join(EDITOR_APT_PACKAGES))
    else:
        log("Editors: skipped.")
    if selection.dependencies:
        log("Project dependencies (rerun only when the project changed):")
        steps_found = False
        for repo in selection.repos:
            if repo.requirements or repo.setup_commands:
                steps = [*repo.requirements, *(" ".join(setup) for setup in repo.setup_commands)]
                log(f"  - {repo.name}: {', '.join(steps)}")
                steps_found = True
        if not steps_found:
            log("  (none for these projects)")


def print_projects(log: Logger = print) -> None:
    log("At camp (installed by the camp setup):")
    for repo in CAMP_REPOSITORIES:
        log(f"  {repo.name:<24} {repo.kind}: {repo.description}")
    log("Other projects (install by name):")
    for repo in OTHER_REPOSITORIES:
        log(f"  {repo.name:<24} {repo.kind}: {repo.description}")


def parse_project_choices(text: str) -> tuple[Repository, ...]:
    """Turn '1, 3, database-dashboard' into projects. Numbers index OTHER_REPOSITORIES."""
    names: list[str] = []
    for token in text.replace(",", " ").split():
        if token.isdigit():
            index = int(token)
            if not 1 <= index <= len(OTHER_REPOSITORIES):
                raise ValueError(f"There is no project number {index}.")
            names.append(OTHER_REPOSITORIES[index - 1].name)
        else:
            names.append(token)
    return find_repositories(names)


def run_line_menu(dry_run: bool = False, workspace: Path = default_workspace()) -> int:
    dependencies = editors = True
    camp_names = ", ".join(repo.name for repo in CAMP_REPOSITORIES)
    while True:
        print()
        print("The Pi Academy Setup")
        print(f"Workspace: {workspace}")
        print(f"Install dependencies: {yes_no(dependencies)}    Install editors: {yes_no(editors)}")
        print(f"1. At camp setup: {camp_names} (default)")
        print("2. Install other projects")
        print("3. Show plan")
        print("d. Turn dependencies on or off")
        print("e. Turn editors on or off")
        print("q. Quit")
        choice = input("Choose an option [1]: ").strip().lower() or "1"

        if choice in {"q", "quit", "exit"}:
            return 0
        if choice == "d":
            dependencies = not dependencies
            continue
        if choice == "e":
            editors = not editors
            continue
        if choice == "1":
            selection = camp_selection(dependencies, editors)
        elif choice == "2":
            for number, repo in enumerate(OTHER_REPOSITORIES, start=1):
                print(f"  {number}. {repo.name} ({repo.kind}) - {repo.description}")
            answer = input("Projects to install (numbers or names, separated by commas; blank to go back): ")
            if not answer.strip():
                continue
            try:
                selection = Selection(parse_project_choices(answer), dependencies, editors)
            except ValueError as error:
                print(error)
                continue
        elif choice == "3":
            print_plan(camp_selection(dependencies, editors), workspace)
            continue
        else:
            print(f"Unknown option: {choice}")
            continue
        failed = install_selection(selection, dry_run=dry_run, workspace=workspace)
        return 1 if failed else 0


ACTIONS = ("camp", "install", "plan", "list", "menu")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install The Pi Academy coding projects.",
        epilog=(
            "camp: install the camp projects, their dependencies, and the editors. "
            "install PROJECT...: install the named projects. "
            "plan [PROJECT...]: show what would be installed. "
            "list: show the project names. menu: plain-text menu."
        ),
    )
    parser.add_argument("action", choices=ACTIONS, nargs="?", default="camp")
    parser.add_argument("projects", nargs="*", metavar="PROJECT", help="project names for install and plan")
    parser.add_argument("--workspace", type=Path, default=default_workspace())
    parser.add_argument("--dry-run", action="store_true", help="show the commands without running them")
    parser.add_argument("--skip-deps", action="store_true", help="do not install apt packages, virtual environments, or Maven/Cargo downloads")
    parser.add_argument("--skip-editors", action="store_true", help="do not install VS Code and the other editors")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.action in ("camp", "list", "menu") and args.projects:
        parser.error(f"{args.action} does not take project names; use 'install PROJECT...' instead.")
    if args.action == "install" and not args.projects:
        parser.error("install needs at least one project name (see 'list').")
    try:
        repos = find_repositories(args.projects) if args.projects else CAMP_REPOSITORIES
    except ValueError as error:
        parser.error(str(error))
    selection = Selection(repos, dependencies=not args.skip_deps, editors=not args.skip_editors)

    if args.action == "list":
        print_projects()
        return 0
    if args.action == "plan":
        print_plan(selection, args.workspace)
        return 0

    needs_sudo = args.action == "menu" or selection_needs_sudo(selection)
    if needs_sudo and not args.dry_run:
        if not authenticate_sudo():
            print("sudo authentication failed.")
            return 1
        with SudoKeepAlive():
            return run_action(args, selection)
    return run_action(args, selection)


def run_action(args: argparse.Namespace, selection: Selection) -> int:
    if args.action == "menu":
        return run_line_menu(dry_run=args.dry_run, workspace=args.workspace)
    failed = install_selection(selection, dry_run=args.dry_run, workspace=args.workspace)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
