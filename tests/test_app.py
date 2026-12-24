from contextlib import suppress
import subprocess
import threading
import unittest
from unittest.mock import patch

from textual.worker import WorkerFailed, WorkerState

from tpa_tui.app import TpaSetupApp
from tpa_tui.config import RUN_MODES


class MenuOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_repos_is_first_and_default_everything_is_last(self):
        app = TpaSetupApp()
        with patch("tpa_tui.app.clone_or_update_repositories", return_value=[]) as repos, patch(
            "tpa_tui.app.install_everything", return_value=[]
        ) as everything:
            async with app.run_test() as pilot:
                ids = [button.id for button in app.query("#actions Button")]
                self.assertEqual(ids, ["repos", "editors", "deps", "optional", "plan", "all", "quit"])
                self.assertEqual(app.focused.id, "repos")
                await pilot.press("enter")
                await app.workers.wait_for_complete()
                await pilot.pause()
        self.assertEqual(repos.call_count, 1)
        self.assertEqual(everything.call_count, 0)

    async def test_arrow_keys_move_between_buttons_and_wrap(self):
        app = TpaSetupApp()
        async with app.run_test() as pilot:
            await pilot.press("down", "down")
            self.assertEqual(app.focused.id, "deps")
            await pilot.press("up")
            self.assertEqual(app.focused.id, "editors")
            await pilot.press("up", "up")
            self.assertEqual(app.focused.id, "quit")
            await pilot.press("down")
            self.assertEqual(app.focused.id, "repos")

    async def test_space_and_enter_run_the_selected_button(self):
        app = TpaSetupApp()
        lines = []
        original = app.log_line

        def capture(line):
            lines.append(line)
            original(line)

        app.log_line = capture
        with patch("tpa_tui.app.sudo_needed", return_value=False), patch(
            "tpa_tui.app.install_everything", return_value=[]
        ) as everything:
            async with app.run_test() as pilot:
                await pilot.press("up", "up")
                self.assertEqual(app.focused.id, "all")
                await pilot.press("space")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(everything.call_count, 1)
                await pilot.press("up", "enter")
                await pilot.pause()
                self.assertEqual(app.focused.id, "plan")
                self.assertIn("Repositories:", lines)


class InstallWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_command_keeps_menu_alive_and_allows_retry(self):
        app = TpaSetupApp()
        lines = []
        original = app.log_line

        def capture(line):
            lines.append(line)
            original(line)

        app.log_line = capture
        failure = subprocess.CalledProcessError(1, ["mvn", "-q", "dependency:go-offline"])
        with patch("tpa_tui.app.install_everything", side_effect=failure, return_value=[]) as install:
            async with app.run_test() as pilot:
                await pilot.press("a")
                with suppress(WorkerFailed):
                    await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertTrue(any("Install failed" in line and "mvn" in line for line in lines))
                self.assertFalse(any(line.startswith("Completed:") for line in lines))
                await pilot.press("p")
                await pilot.pause()
                self.assertIn("Repositories:", lines)
                install.side_effect = None
                await pilot.press("a")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(install.call_count, 2)
                self.assertIn("Completed: install_all_projects", lines)

    async def test_all_install_workers_handle_missing_executable(self):
        cases = (
            ("install_repos", "clone_or_update_repositories"),
            ("install_standard_dependencies", "install_dependencies"),
            ("install_optional_projects", "clone_or_update_repositories"),
            ("install_editor_packages", "install_apt_packages"),
            ("install_all_projects", "install_everything"),
        )
        for method, dependency in cases:
            with self.subTest(method=method):
                app = TpaSetupApp()
                with patch(f"tpa_tui.app.{dependency}", side_effect=FileNotFoundError("missing executable")):
                    async with app.run_test() as pilot:
                        worker = getattr(app, method)()
                        with self.assertRaises(WorkerFailed):
                            await worker.wait()
                        await pilot.pause()
                        self.assertEqual(worker.state, WorkerState.ERROR)
                        self.assertIsInstance(worker.error, FileNotFoundError)
                        self.assertFalse(worker.exit_on_error)

    async def test_second_install_is_refused_while_one_is_running(self):
        app = TpaSetupApp()
        lines = []
        original = app.log_line

        def capture(line):
            lines.append(line)
            original(line)

        app.log_line = capture
        release = threading.Event()
        with patch("tpa_tui.app.install_everything", side_effect=lambda **_: release.wait(5) and []) as install:
            async with app.run_test() as pilot:
                mode_before = app.mode.name
                await pilot.press("a")
                await pilot.press("r")
                await pilot.press("m")
                release.set()
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(install.call_count, 1)
                self.assertIn("An install is already running; wait for it to finish.", lines)
                self.assertEqual(app.mode.name, mode_before)

    async def test_mode_key_cycles_and_is_used_for_installs(self):
        app = TpaSetupApp(mode=RUN_MODES["standard"])
        with patch("tpa_tui.app.install_everything", return_value=[]) as install:
            async with app.run_test() as pilot:
                await pilot.press("m")
                self.assertEqual(app.mode.name, "home")
                await pilot.press("m")
                self.assertEqual(app.mode.name, "camp")
                await pilot.press("a")
                await app.workers.wait_for_complete()
                await pilot.pause()
        self.assertEqual(install.call_args.kwargs["mode"].name, "camp")

    async def test_returned_failures_are_not_reported_as_completed(self):
        cases = (
            ("r", "clone_or_update_repositories", "install_repos"),
            ("d", "install_dependencies", "install_standard_dependencies"),
            ("a", "install_everything", "install_all_projects"),
        )
        for key, dependency, worker_name in cases:
            with self.subTest(worker=worker_name):
                app = TpaSetupApp()
                lines = []
                original = app.log_line

                def capture(line, original=original):
                    lines.append(line)
                    original(line)

                app.log_line = capture
                with patch(f"tpa_tui.app.{dependency}", return_value=["gpio-led-api"]):
                    async with app.run_test() as pilot:
                        await pilot.press(key)
                        with suppress(WorkerFailed):
                            await app.workers.wait_for_complete()
                        await pilot.pause()
                self.assertIn(f"Finished with problems ({worker_name}): problems in gpio-led-api.", lines)
                self.assertNotIn(f"Completed: {worker_name}", lines)

    async def test_optional_install_reports_failures_from_both_steps(self):
        app = TpaSetupApp()
        lines = []
        original = app.log_line

        def capture(line):
            lines.append(line)
            original(line)

        app.log_line = capture
        with patch("tpa_tui.app.clone_or_update_repositories", return_value=["object_detection_demo"]), patch(
            "tpa_tui.app.install_dependencies", return_value=["sort-algo-visualizer"]
        ):
            async with app.run_test() as pilot:
                app.action_optional()
                with suppress(WorkerFailed):
                    await app.workers.wait_for_complete()
                await pilot.pause()
        self.assertIn(
            "Finished with problems (install_optional_projects): problems in object_detection_demo, sort-algo-visualizer.",
            lines,
        )


if __name__ == "__main__":
    unittest.main()
