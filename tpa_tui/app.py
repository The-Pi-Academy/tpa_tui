from __future__ import annotations

import argparse
import dataclasses
from collections import deque
from collections.abc import Callable
from pathlib import Path

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.worker import Worker, WorkerState
from textual.widgets import Button, DataTable, Footer, Header, Log, Static

from .config import EDITOR_APT_PACKAGES, OPTIONAL_REPOSITORIES, REPOSITORIES, DEFAULT_RUN_MODE, RUN_MODES, RunMode
from .installer import (
    Runner,
    SetupIncomplete,
    clone_or_update_repositories,
    default_workspace,
    install_apt_packages,
    install_dependencies,
    SudoKeepAlive,
    authenticate_sudo,
    has_command,
    install_everything,
    maybe_install_vscode_repo,
    sudo_cached,
    sudo_needed,
    print_plan,
    raise_if_failed,
    resolve_mode,
)


class ActionMenu(Vertical):
    """The button column: up/down move between buttons, Enter or Space runs one."""

    BINDINGS = [
        Binding("up", "move(-1)", "Up", show=False),
        Binding("down", "move(1)", "Down", show=False),
        Binding("space", "press", "Run", show=False),
    ]

    def action_move(self, step: int) -> None:
        buttons = list(self.query(Button))
        if not buttons:
            return
        focused = self.app.focused
        if focused in buttons:
            index = (buttons.index(focused) + step) % len(buttons)
        else:
            index = 0 if step > 0 else len(buttons) - 1
        buttons[index].focus()

    def action_press(self) -> None:
        # Enter is handled by Button itself; Space does the same thing here.
        focused = self.app.focused
        if isinstance(focused, Button) and focused in self.query(Button):
            focused.press()


class TpaSetupApp(App[None]):
    CSS = """
    Screen {
        background: #1f1408;
        color: #fff8ed;
    }

    Header, Footer {
        background: #d17914;
        color: #1f1408;
    }

    #title {
        padding: 0 2;
        background: #2b1b0d;
        color: #fff8ed;
        border: tall #d17914;
        height: auto;
    }

    #actions {
        width: 34;
        padding: 1;
        background: #2b1b0d;
        border-right: solid #d17914;
    }

    Button {
        width: 100%;
        margin-bottom: 1;
    }

    Button.-primary {
        background: #d17914;
        color: #1f1408;
    }

    #repos {
        height: 12;
        border: tall #d17914;
    }

    #log {
        border: tall #d17914;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit", priority=True),
        Binding("p", "plan", "Plan", priority=True),
        Binding("r", "repos", "Repos", priority=True),
        Binding("d", "dependencies", "Deps", priority=True),
        Binding("a", "all", "All", priority=True),
        Binding("m", "cycle_mode", "Mode", priority=True),
    ]

    def __init__(self, workspace: Path | None = None, mode: RunMode | None = None) -> None:
        super().__init__()
        self.workspace = workspace or default_workspace()
        self.mode = mode or resolve_mode()
        # Output from installer threads is queued here and written in batches by
        # a timer, so a chatty apt/pip run never waits on the screen to redraw.
        self.pending_lines: deque[str] = deque()
        self.install_worker: Worker | None = None
        self.sudo_keepalive: SudoKeepAlive | None = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(self.title_text(), id="title")
        with Horizontal():
            with ActionMenu(id="actions"):
                # First button gets focus at startup, so Enter runs the default.
                yield Button("Download or Update Repositories", id="repos", variant="primary")
                yield Button("Install Editors", id="editors")
                yield Button("Install Dependencies", id="deps")
                yield Button("Install Optional + Heavy Projects", id="optional")
                yield Button("Show Dry-Run Plan", id="plan")
                yield Button("Install / Update Everything", id="all")
                yield Button("Quit", id="quit")
            with Vertical():
                table = DataTable(id="repos")
                table.add_columns("Repository", "Kind", "Notes")
                for repo in REPOSITORIES:
                    table.add_row(repo.name, repo.kind, "heavy deps opt-in" if repo.heavy else "standard")
                for repo in OPTIONAL_REPOSITORIES:
                    table.add_row(repo.name, repo.kind, "optional")
                yield table
                yield Log(id="log", highlight=True, max_lines=5000)
        yield Footer()

    def on_mount(self) -> None:
        self.title = "The Pi Academy Setup"
        self.set_interval(0.2, self.flush_pending_lines)
        self.log_line(f"Run mode: {self.mode.label}. Press 'm' to change it.")
        self.log_line("Ready. Use the arrow keys to pick an option and Enter or Space to run it.")
        self.log_line("Shortcuts: 'r' repositories, 'a' everything, 'p' preview the plan.")

    def title_text(self) -> str:
        return (
            "The Pi Academy Setup\n"
            f"Run mode: {self.mode.label} - {self.mode.description} (press m to change)\n"
            f"Workspace: {self.workspace}"
        )

    def log_line(self, line: str) -> None:
        self.query_one("#log", Log).write_line(line)

    def queue_line(self, line: str) -> None:
        # Called from worker threads; deque.append is thread-safe.
        self.pending_lines.append(line)

    def flush_pending_lines(self) -> None:
        lines: list[str] = []
        while self.pending_lines:
            lines.append(self.pending_lines.popleft())
        if lines:
            self.query_one("#log", Log).write_lines(lines)

    def busy(self) -> bool:
        return self.install_worker is not None and not self.install_worker.is_finished

    def start(self, message: str, worker: Callable[[], Worker], sudo: bool = True) -> None:
        # Two installs at once would fight over the apt/dpkg lock.
        if self.busy():
            self.log_line("An install is already running; wait for it to finish.")
            return
        if sudo and not self.ensure_sudo():
            return
        self.log_line(message)
        self.install_worker = worker()

    def ensure_sudo(self) -> bool:
        """Ask for the sudo password on the real terminal, outside the TUI.

        Typing a password into a terminal the TUI is also reading from drops
        keystrokes, so the TUI is suspended while sudo prompts.
        """
        if not sudo_needed():
            return True
        if not sudo_cached():
            with self.suspend():
                ok = authenticate_sudo()
            if not ok:
                self.log_line("sudo password was not accepted. Press the button again to retry.")
                return False
        if self.sudo_keepalive is None:
            self.sudo_keepalive = SudoKeepAlive().start()
        return True

    def stop_sudo_keepalive(self) -> None:
        if self.sudo_keepalive is not None:
            self.sudo_keepalive.stop()
            self.sudo_keepalive = None

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.state in (WorkerState.ERROR, WorkerState.SUCCESS, WorkerState.CANCELLED):
            self.stop_sudo_keepalive()
        if event.state in (WorkerState.ERROR, WorkerState.SUCCESS):
            self.flush_pending_lines()
        if event.state == WorkerState.ERROR and isinstance(event.worker.error, SetupIncomplete):
            self.log_line(f"Finished with problems ({event.worker.name}): {event.worker.error}.")
            self.log_line("Everything else was set up. Review the output above, then rerun to retry the failed steps.")
        elif event.state == WorkerState.ERROR:
            error = event.worker.error
            self.log_line(f"Install failed ({event.worker.name}): {type(error).__name__}: {error}")
            self.log_line(
                "Setup stopped before completion. Review the command output above, "
                "resolve the error, then retry. The setup menu is still available."
            )
        elif event.state == WorkerState.SUCCESS:
            self.log_line(f"Completed: {event.worker.name}")

    def runner(self) -> Runner:
        return Runner(log=self.queue_line)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "all":
                self.action_all()
            case "repos":
                self.action_repos()
            case "editors":
                self.install_editors()
            case "deps":
                self.action_dependencies()
            case "optional":
                self.action_optional()
            case "plan":
                self.action_plan()
            case "quit":
                self.exit()

    def action_cycle_mode(self) -> None:
        if self.busy():
            self.log_line("Wait for the current install to finish before changing the run mode.")
            return
        names = list(RUN_MODES)
        self.mode = RUN_MODES[names[(names.index(self.mode.name) + 1) % len(names)]]
        self.query_one("#title", Static).update(self.title_text())
        self.log_line(f"Run mode: {self.mode.label} - {self.mode.description}")

    def action_plan(self) -> None:
        print_plan(mode=self.mode, workspace=self.workspace, log=self.log_line)

    def action_repos(self) -> None:
        self.start("Starting repository download/update...", self.install_repos, sudo=not has_command("git"))

    @work(thread=True, exit_on_error=False)
    def install_repos(self) -> None:
        raise_if_failed(
            clone_or_update_repositories(
                self.runner(),
                self.workspace,
                include_optional=self.mode.include_optional,
                shallow=self.mode.shallow_clone,
            )
        )

    def action_dependencies(self) -> None:
        self.start("Starting dependency install...", self.install_standard_dependencies)

    @work(thread=True, exit_on_error=False)
    def install_standard_dependencies(self) -> None:
        raise_if_failed(
            install_dependencies(self.runner(), self.workspace, dataclasses.replace(self.mode, editors=False))
        )

    def action_optional(self) -> None:
        self.start("Starting optional/heavy project install...", self.install_optional_projects)

    @work(thread=True, exit_on_error=False)
    def install_optional_projects(self) -> None:
        mode = dataclasses.replace(self.mode, include_heavy=True, include_optional=True, editors=False)
        runner = self.runner()
        failed = clone_or_update_repositories(runner, self.workspace, include_optional=True, shallow=mode.shallow_clone)
        failed += install_dependencies(runner, self.workspace, mode)
        raise_if_failed(failed)

    def install_editors(self) -> None:
        self.start("Starting editor install...", self.install_editor_packages)

    @work(thread=True, exit_on_error=False)
    def install_editor_packages(self) -> None:
        runner = self.runner()
        maybe_install_vscode_repo(runner)
        install_apt_packages(runner, EDITOR_APT_PACKAGES, refresh=self.mode.refresh_apt)

    def action_all(self) -> None:
        self.start(f"Starting full install/update ({self.mode.label})...", self.install_all_projects)

    @work(thread=True, exit_on_error=False)
    def install_all_projects(self) -> None:
        raise_if_failed(install_everything(workspace=self.workspace, mode=self.mode, log=self.queue_line))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="The Pi Academy setup TUI.")
    parser.add_argument("--mode", choices=tuple(RUN_MODES), help=f"Run mode preset (default: $TPA_MODE or {DEFAULT_RUN_MODE}).")
    args = parser.parse_args(argv)
    TpaSetupApp(mode=resolve_mode(args.mode)).run()
