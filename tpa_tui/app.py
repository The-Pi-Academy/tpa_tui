from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable
from pathlib import Path

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.worker import Worker, WorkerState
from textual.widgets import Button, Checkbox, Footer, Header, Log, Static

from .config import CAMP_REPOSITORIES, OTHER_REPOSITORIES, Repository, Selection

# Every project, camp projects first. The camp projects start out checked.
PROJECTS = CAMP_REPOSITORIES + OTHER_REPOSITORIES
from .installer import (
    SetupIncomplete,
    SudoKeepAlive,
    authenticate_sudo,
    default_workspace,
    install_selection,
    print_plan,
    raise_if_failed,
    selection_needs_sudo,
    sudo_cached,
    sudo_needed,
)


class ActionMenu(VerticalScroll, can_focus=False):
    """The left column: up/down move between buttons and checkboxes, Enter or Space uses one."""

    BINDINGS = [
        Binding("up", "move(-1)", "Up", show=False),
        Binding("down", "move(1)", "Down", show=False),
        Binding("space", "press", "Run", show=False),
    ]

    def action_move(self, step: int) -> None:
        widgets = list(self.query("Button, Checkbox"))
        if not widgets:
            return
        focused = self.app.focused
        if focused in widgets:
            index = (widgets.index(focused) + step) % len(widgets)
        else:
            index = 0 if step > 0 else len(widgets) - 1
        widgets[index].focus()

    def action_press(self) -> None:
        # Checkboxes toggle on Space by themselves; Space also presses a button, like Enter does.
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
        border: none;
        border-bottom: solid #d17914;
        height: auto;
    }

    #actions {
        width: 40;
        padding: 0 1;
        background: #2b1b0d;
        border-right: solid #d17914;
    }

    #actions Button {
        width: 100%;
        height: 1;
        border: none;
        margin: 0;
    }

    #actions Button.-primary {
        background: #d17914;
        color: #1f1408;
    }

    #actions Checkbox {
        height: 1;
        border: none;
        padding: 0 1;
        background: transparent;
    }

    #actions Checkbox:focus {
        background: #d17914;
        color: #1f1408;
    }

    #actions .heading {
        margin-top: 1;
        color: #d17914;
        text-style: bold;
    }

    #actions .heading.first {
        margin-top: 0;
    }

    #log {
        border: tall #d17914;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit", priority=True),
        Binding("g", "go", "Go", priority=True),
        Binding("p", "plan", "Plan", priority=True),
    ]

    def __init__(self, workspace: Path | None = None) -> None:
        super().__init__()
        self.workspace = workspace or default_workspace()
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
                yield Static("Options", classes="heading first")
                yield Checkbox("Install dependencies", True, id="option-deps")
                yield Checkbox("Install editors", True, id="option-editors")
                yield Static("Projects", classes="heading")
                for index, repo in enumerate(PROJECTS):
                    yield Checkbox(repo.name, repo.camp, id=f"project-{index}")
                yield Button("Go", id="go", variant="primary")
                yield Button("Show Plan", id="plan")
                yield Button("Quit", id="quit")
            yield Log(id="log", highlight=True, max_lines=5000)
        yield Footer()

    def on_mount(self) -> None:
        self.title = "The Pi Academy Setup"
        self.set_interval(0.2, self.flush_pending_lines)
        # Go has focus at startup, so Enter runs the camp setup (the checked camp projects).
        self.query_one("#go", Button).focus()
        self.log_line("Up/down arrows move.")
        self.log_line("Space or Enter chooses.")
        self.log_line("Camp projects are checked.")
        self.log_line("Check more, then Go ('g').")
        self.log_line("'p' shows the plan.")

    def title_text(self) -> str:
        return f"Camp projects are checked. Go installs the checked projects.\nWorkspace: {self.workspace}"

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
                self.log_line("sudo password was not accepted. Choose the option again to retry.")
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

    def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "go":
                self.action_go()
            case "plan":
                self.action_plan()
            case "quit":
                self.exit()

    def checked_projects(self) -> tuple[Repository, ...]:
        return tuple(
            repo for index, repo in enumerate(PROJECTS) if self.query_one(f"#project-{index}", Checkbox).value
        )

    def selection(self, repos: tuple[Repository, ...]) -> Selection:
        return Selection(
            repos,
            dependencies=self.query_one("#option-deps", Checkbox).value,
            editors=self.query_one("#option-editors", Checkbox).value,
        )

    def start_install(self, message: str, selection: Selection) -> None:
        self.start(message, lambda: self.install_projects(selection), sudo=selection_needs_sudo(selection))

    def action_go(self) -> None:
        repos = self.checked_projects()
        if not repos:
            self.log_line("Check at least one project first.")
            return
        self.start_install(f"Starting install of {', '.join(repo.name for repo in repos)}...", self.selection(repos))

    def action_plan(self) -> None:
        repos = self.checked_projects()
        if not repos:
            self.log_line("Check at least one project first.")
            return
        print_plan(self.selection(repos), self.workspace, self.log_line)

    @work(thread=True, exit_on_error=False)
    def install_projects(self, selection: Selection) -> None:
        raise_if_failed(install_selection(selection, workspace=self.workspace, log=self.queue_line))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="The Pi Academy setup TUI.")
    parser.add_argument("--workspace", type=Path, default=default_workspace())
    args = parser.parse_args(argv)
    TpaSetupApp(workspace=args.workspace).run()
