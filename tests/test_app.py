from contextlib import suppress
import subprocess
import threading
import unittest
from unittest.mock import patch

from textual.worker import WorkerFailed, WorkerState

from tpa_tui.app import PROJECTS, TpaSetupApp
from tpa_tui.config import CAMP_REPOSITORIES, OTHER_REPOSITORIES


def capture_log(app):
    lines = []
    original = app.log_line

    def capture(line):
        lines.append(line)
        original(line)

    app.log_line = capture
    return lines


def without_sudo():
    return patch("tpa_tui.app.sudo_needed", return_value=False)


def project_index(name):
    return [repo.name for repo in PROJECTS].index(name)


async def toggle(app, pilot, widget_id):
    """Focus a checkbox and press Space on it, like a user arrowing to it."""
    app.query_one(f"#{widget_id}").focus()
    await pilot.press("space")


class MenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_has_options_then_every_project_then_go_plan_quit(self):
        app = TpaSetupApp()
        async with app.run_test():
            ids = [widget.id for widget in app.query("#actions Button, #actions Checkbox")]
        self.assertEqual(
            ids,
            ["option-deps", "option-editors"]
            + [f"project-{index}" for index in range(len(PROJECTS))]
            + ["go", "plan", "quit"],
        )

    async def test_camp_projects_are_listed_first_and_checked_by_default(self):
        app = TpaSetupApp()
        async with app.run_test():
            labels = [str(app.query_one(f"#project-{i}").label) for i in range(len(PROJECTS))]
            checked = [app.query_one(f"#project-{i}").value for i in range(len(PROJECTS))]
            options = [app.query_one("#option-deps").value, app.query_one("#option-editors").value]
        self.assertEqual(labels, [repo.name for repo in CAMP_REPOSITORIES + OTHER_REPOSITORIES])
        self.assertEqual(checked, [True] * len(CAMP_REPOSITORIES) + [False] * len(OTHER_REPOSITORIES))
        self.assertEqual(options, [True, True])

    async def test_go_has_focus_at_startup(self):
        app = TpaSetupApp()
        async with app.run_test():
            self.assertEqual(app.focused.id, "go")

    async def test_arrow_keys_move_between_buttons_and_checkboxes_and_wrap(self):
        app = TpaSetupApp()
        async with app.run_test() as pilot:
            await pilot.press("down")
            self.assertEqual(app.focused.id, "plan")
            await pilot.press("down", "down")
            self.assertEqual(app.focused.id, "option-deps")
            await pilot.press("up")
            self.assertEqual(app.focused.id, "quit")
            await pilot.press("up", "up")
            self.assertEqual(app.focused.id, "go")
            await pilot.press("up")
            self.assertEqual(app.focused.id, f"project-{len(PROJECTS) - 1}")

    async def test_space_and_enter_toggle_checkboxes(self):
        app = TpaSetupApp()
        async with app.run_test() as pilot:
            await pilot.press("down", "down", "down")
            self.assertEqual(app.focused.id, "option-deps")
            await pilot.press("space")
            self.assertFalse(app.query_one("#option-deps").value)
            await pilot.press("enter")
            self.assertTrue(app.query_one("#option-deps").value)

    async def test_space_runs_the_focused_button(self):
        app = TpaSetupApp()
        lines = capture_log(app)
        async with app.run_test() as pilot:
            await pilot.press("down")
            self.assertEqual(app.focused.id, "plan")
            await pilot.press("space")
            await pilot.pause()
        self.assertTrue(any(line.startswith("Projects (") for line in lines))


class InstallTests(unittest.IsolatedAsyncioTestCase):
    async def run_go(self, app, *keys, key="g"):
        """Run the app with install_selection mocked, press keys then Go, and return the mock."""
        with without_sudo(), patch("tpa_tui.app.install_selection", return_value=[]) as install:
            async with app.run_test() as pilot:
                for step in keys:
                    await step(app, pilot)
                await pilot.press(key)
                await app.workers.wait_for_complete()
                await pilot.pause()
        return install

    async def test_enter_on_go_runs_the_camp_setup(self):
        install = await self.run_go(TpaSetupApp(), key="enter")
        selection = install.call_args.args[0]
        self.assertEqual(selection.repos, CAMP_REPOSITORIES)
        self.assertTrue(selection.dependencies)
        self.assertTrue(selection.editors)

    async def test_g_key_runs_go(self):
        install = await self.run_go(TpaSetupApp())
        self.assertEqual(install.call_args.args[0].repos, CAMP_REPOSITORIES)

    async def test_the_go_button_runs_go(self):
        app = TpaSetupApp()
        with without_sudo(), patch("tpa_tui.app.install_selection", return_value=[]) as install:
            async with app.run_test() as pilot:
                await pilot.click("#go")
                await app.workers.wait_for_complete()
                await pilot.pause()
        self.assertEqual(install.call_args.args[0].repos, CAMP_REPOSITORIES)

    async def test_unchecking_options_skips_dependencies_and_editors(self):
        install = await self.run_go(
            TpaSetupApp(),
            lambda app, pilot: toggle(app, pilot, "option-deps"),
            lambda app, pilot: toggle(app, pilot, "option-editors"),
        )
        selection = install.call_args.args[0]
        self.assertEqual(selection.repos, CAMP_REPOSITORIES)
        self.assertFalse(selection.dependencies)
        self.assertFalse(selection.editors)

    async def test_checking_other_projects_adds_them_to_the_camp_projects(self):
        database = project_index("database-dashboard")
        kiosk = project_index("digital-kiosk")
        install = await self.run_go(
            TpaSetupApp(),
            lambda app, pilot: toggle(app, pilot, f"project-{kiosk}"),
            lambda app, pilot: toggle(app, pilot, f"project-{database}"),
        )
        names = [repo.name for repo in install.call_args.args[0].repos]
        # Always in catalog order, whichever was checked first.
        self.assertEqual(names, [repo.name for repo in CAMP_REPOSITORIES] + ["database-dashboard", "digital-kiosk"])

    async def test_a_camp_project_can_be_unchecked(self):
        install = await self.run_go(
            TpaSetupApp(), lambda app, pilot: toggle(app, pilot, f"project-{project_index('turtle-race')}")
        )
        self.assertEqual([repo.name for repo in install.call_args.args[0].repos], ["simple-website", "pizza-delivery-game"])

    async def test_go_with_nothing_checked_asks_for_a_choice(self):
        app = TpaSetupApp()
        lines = capture_log(app)
        install = await self.run_go(
            app, *[(lambda app, pilot, i=i: toggle(app, pilot, f"project-{i}")) for i in range(len(CAMP_REPOSITORIES))]
        )
        self.assertEqual(install.call_count, 0)
        self.assertIn("Check at least one project first.", lines)

    async def test_plan_covers_the_checked_projects(self):
        app = TpaSetupApp()
        lines = capture_log(app)
        async with app.run_test() as pilot:
            await pilot.press("p")
            await pilot.pause()
            self.assertIn("  - turtle-race (Python/Turtle)", lines)
            self.assertNotIn("  - gpio-buttons (Python/GPIO)", lines)
            lines.clear()
            await toggle(app, pilot, f"project-{project_index('gpio-buttons')}")
            await pilot.press("p")
            await pilot.pause()
            self.assertIn("  - gpio-buttons (Python/GPIO)", lines)
            self.assertIn("  - turtle-race (Python/Turtle)", lines)

    async def test_failed_command_keeps_menu_alive_and_allows_retry(self):
        app = TpaSetupApp()
        lines = capture_log(app)
        failure = subprocess.CalledProcessError(1, ["mvn", "-q", "dependency:go-offline"])
        with without_sudo(), patch("tpa_tui.app.install_selection", side_effect=failure, return_value=[]) as install:
            async with app.run_test() as pilot:
                await pilot.press("g")
                with suppress(WorkerFailed):
                    await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertTrue(any("Install failed" in line and "mvn" in line for line in lines))
                self.assertFalse(any(line.startswith("Completed:") for line in lines))
                await pilot.press("p")
                await pilot.pause()
                self.assertIn("Workspace: " + str(app.workspace), lines)
                install.side_effect = None
                await pilot.press("g")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(install.call_count, 2)
                self.assertIn("Completed: install_projects", lines)

    async def test_install_worker_handles_missing_executable(self):
        app = TpaSetupApp()
        with patch("tpa_tui.app.install_selection", side_effect=FileNotFoundError("missing executable")):
            async with app.run_test() as pilot:
                worker = app.install_projects(app.selection(CAMP_REPOSITORIES))
                with self.assertRaises(WorkerFailed):
                    await worker.wait()
                await pilot.pause()
                self.assertEqual(worker.state, WorkerState.ERROR)
                self.assertIsInstance(worker.error, FileNotFoundError)
                self.assertFalse(worker.exit_on_error)

    async def test_second_install_is_refused_while_one_is_running(self):
        app = TpaSetupApp()
        lines = capture_log(app)
        release = threading.Event()
        with without_sudo(), patch(
            "tpa_tui.app.install_selection", side_effect=lambda *_, **__: release.wait(5) and []
        ) as install:
            async with app.run_test() as pilot:
                await pilot.press("g")
                await pilot.press("g")
                release.set()
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(install.call_count, 1)
                self.assertIn("An install is already running; wait for it to finish.", lines)

    async def test_returned_failures_are_not_reported_as_completed(self):
        app = TpaSetupApp()
        lines = capture_log(app)
        with without_sudo(), patch("tpa_tui.app.install_selection", return_value=["gpio-led-api"]):
            async with app.run_test() as pilot:
                await pilot.press("g")
                with suppress(WorkerFailed):
                    await app.workers.wait_for_complete()
                await pilot.pause()
        self.assertIn("Finished with problems (install_projects): problems in gpio-led-api.", lines)
        self.assertNotIn("Completed: install_projects", lines)

    async def test_sudo_is_asked_for_only_when_the_install_needs_it(self):
        for needs_sudo, expected_calls in ((False, 0), (True, 1)):
            with self.subTest(needs_sudo=needs_sudo):
                app = TpaSetupApp()
                with patch("tpa_tui.app.install_selection", return_value=[]), patch(
                    "tpa_tui.app.selection_needs_sudo", return_value=needs_sudo
                ), patch.object(TpaSetupApp, "ensure_sudo", return_value=True) as ensure:
                    async with app.run_test() as pilot:
                        await pilot.press("g")
                        await app.workers.wait_for_complete()
                self.assertEqual(ensure.call_count, expected_calls)


if __name__ == "__main__":
    unittest.main()
