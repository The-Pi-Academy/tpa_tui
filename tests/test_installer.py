import contextlib
import dataclasses
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tpa_tui import installer
from tpa_tui.config import RUN_MODES, Repository


class RecordingRunner(installer.Runner):
    def __init__(self, fail: set[str] = frozenset()):
        super().__init__(dry_run=False, log=self.lines_append)
        self.lines: list[str] = []
        self.commands: list[tuple[str, ...]] = []
        self.fail = fail

    def lines_append(self, line):
        self.lines.append(line)

    def child(self, prefix):
        return self

    def run(self, command, cwd=None, check=True):
        command = tuple(command)
        self.commands.append(command)
        if command[:3] == ("python3", "-m", "venv"):
            # Like the real command, leave a venv behind even if a later step fails.
            venv = Path(command[-1])
            python = venv / "bin" / "python"
            python.parent.mkdir(parents=True, exist_ok=True)
            python.touch()
            system_site = "true" if "--system-site-packages" in command else "false"
            (venv / "pyvenv.cfg").write_text(f"home = /usr/bin\ninclude-system-site-packages = {system_site}\n")
        if any(name in " ".join(command) for name in self.fail):
            if check:
                raise subprocess.CalledProcessError(1, command)
            return 1
        return 0


class ResolveModeTests(unittest.TestCase):
    def test_default_is_camp(self):
        with patch.dict("os.environ", clear=True):
            self.assertEqual(installer.resolve_mode().name, "camp")

    def test_env_var_selects_mode(self):
        with patch.dict("os.environ", {"TPA_MODE": "camp"}):
            self.assertEqual(installer.resolve_mode().name, "camp")

    def test_flags_override_preset(self):
        mode = installer.resolve_mode("camp", include_heavy=True)
        self.assertTrue(mode.include_heavy)
        self.assertTrue(mode.shallow_clone)

    def test_unknown_mode(self):
        with self.assertRaises(ValueError):
            installer.resolve_mode("beach")

    def test_include_editors_keeps_the_rest_of_camp(self):
        camp = installer.resolve_mode("camp")
        mode = installer.resolve_mode("camp", include_editors=True)
        self.assertFalse(camp.editors)
        self.assertTrue(mode.editors)
        self.assertEqual(dataclasses.replace(mode, editors=False), camp)

    def test_include_and_skip_editors_conflict(self):
        with self.assertRaises(ValueError):
            installer.resolve_mode("camp", skip_editors=True, include_editors=True)


class CommandLineTests(unittest.TestCase):
    def run_main(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = installer.main(list(argv))
        return code, output.getvalue().splitlines()

    def test_camp_plan_with_include_editors_lists_editors(self):
        code, lines = self.run_main("plan", "--mode", "camp", "--include-editors")
        self.assertEqual(code, 0)
        self.assertNotIn("Editors: skipped in this mode.", lines)
        self.assertIn("thonny", " ".join(lines))
        self.assertIn("  - sort-algo-visualizer (C++/Rust, heavy deps skipped)", lines)

    def test_camp_all_with_include_editors_installs_editors_with_shallow_clones(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(installer, "apt_available", return_value=True), patch.object(
            installer, "installed_apt_packages", return_value=set()
        ), patch.object(installer, "apt_package_available", return_value=True):
            code, lines = self.run_main("all", "--mode", "camp", "--include-editors", "--dry-run", "--workspace", tmp)
        self.assertEqual(code, 0)
        self.assertTrue(any(line.startswith("$ sudo apt-get install -y code thonny geany mousepad nano") for line in lines))
        self.assertTrue(any("git clone --depth 1" in line for line in lines))

    def test_include_and_skip_editors_together_is_an_error(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as caught:
            installer.main(["plan", "--include-editors", "--skip-editors"])
        self.assertEqual(caught.exception.code, 2)


@patch("tpa_tui.installer.apt_available", return_value=True)
@patch("tpa_tui.installer.apt_package_available", return_value=True)
class AptTests(unittest.TestCase):
    def test_skips_apt_when_everything_installed(self, *_):
        runner = RecordingRunner()
        with patch("tpa_tui.installer.installed_apt_packages", return_value={"git", "curl"}):
            installer.install_apt_packages(runner, ("git", "curl"))
        self.assertEqual(runner.commands, [])

    def test_installs_only_missing_and_updates_once(self, *_):
        runner = RecordingRunner()
        with patch("tpa_tui.installer.installed_apt_packages", return_value={"git"}):
            installer.install_apt_packages(runner, ("git", "curl"))
            installer.install_apt_packages(runner, ("git", "nano"))
        self.assertEqual(
            runner.commands,
            [
                ("sudo", "apt-get", "update"),
                ("sudo", "apt-get", "install", "-y", "curl"),
                ("sudo", "apt-get", "install", "-y", "nano"),
            ],
        )

    def test_refresh_installs_everything(self, *_):
        runner = RecordingRunner()
        with patch("tpa_tui.installer.installed_apt_packages", return_value={"git", "curl"}):
            installer.install_apt_packages(runner, ("git", "curl"), refresh=True)
        self.assertEqual(
            runner.commands,
            [("sudo", "apt-get", "update"), ("sudo", "apt-get", "install", "-y", "git", "curl")],
        )


def git(*args, cwd):
    subprocess.run(("git", *args), cwd=cwd, check=True, capture_output=True)


class RepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.repo_dir = self.workspace / "demo"
        self.repo_dir.mkdir()
        git("init", "-q", cwd=self.repo_dir)
        (self.repo_dir / "README").write_text("hi")
        git("add", ".", cwd=self.repo_dir)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=self.repo_dir)
        self.repo = Repository("demo", "unused", "Java", "demo", setup_commands=(("true",),))

    def tearDown(self):
        self.tmp.cleanup()

    def test_dependency_setup_skipped_until_repo_changes(self):
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, self.repo, self.repo_dir)
        installer.install_repo_dependencies(runner, self.repo, self.repo_dir)
        self.assertEqual(runner.commands, [("true",)])
        self.assertIn("demo: dependencies up to date (repo unchanged since last setup).", runner.lines)

        (self.repo_dir / "README").write_text("changed")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "change", cwd=self.repo_dir)
        installer.install_repo_dependencies(runner, self.repo, self.repo_dir)
        self.assertEqual(runner.commands, [("true",), ("true",)])

    def test_force_always_reruns(self):
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, self.repo, self.repo_dir)
        installer.install_repo_dependencies(runner, self.repo, self.repo_dir, force=True)
        self.assertEqual(runner.commands, [("true",), ("true",)])

    def test_failed_setup_is_retried(self):
        failing = RecordingRunner(fail={"true"})
        with self.assertRaises(subprocess.CalledProcessError):
            installer.install_repo_dependencies(failing, self.repo, self.repo_dir)
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, self.repo, self.repo_dir)
        self.assertEqual(runner.commands, [("true",)])

    def python_repo(self):
        (self.repo_dir / "requirements.txt").write_text("flask\n")
        git("add", ".", cwd=self.repo_dir)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "reqs", cwd=self.repo_dir)
        return Repository("demo", "unused", "Python", "demo", requirements=("requirements.txt",))

    def pip_installs(self, runner):
        return [command for command in runner.commands if command[1:5] == ("-m", "pip", "install", "-r")]

    def test_uncommitted_requirements_edit_triggers_rebuild(self):
        repo = self.python_repo()
        installer.install_repo_dependencies(RecordingRunner(), repo, self.repo_dir)
        (self.repo_dir / "requirements.txt").write_text("flask\nrequests\n")
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, repo, self.repo_dir)
        self.assertEqual(len(self.pip_installs(runner)), 1)

    def test_uncommitted_pom_edit_triggers_rebuild(self):
        (self.repo_dir / "pom.xml").write_text("<project/>")
        git("add", ".", cwd=self.repo_dir)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pom", cwd=self.repo_dir)
        installer.install_repo_dependencies(RecordingRunner(), self.repo, self.repo_dir)
        (self.repo_dir / "pom.xml").write_text("<project><dependencies/></project>")
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, self.repo, self.repo_dir)
        self.assertEqual(runner.commands, [("true",)])

    def test_failed_repair_is_retried_despite_old_success_stamp(self):
        repo = self.python_repo()
        installer.install_repo_dependencies(RecordingRunner(), repo, self.repo_dir)
        self.assertTrue((self.repo_dir / ".git" / installer.DEPS_STAMP).exists())

        # The venv disappears, and the rebuild fails after recreating it.
        (self.repo_dir / ".venv" / "bin" / "python").unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            installer.install_repo_dependencies(RecordingRunner(fail={"pip"}), repo, self.repo_dir)
        self.assertTrue((self.repo_dir / ".venv" / "bin" / "python").exists())

        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, repo, self.repo_dir)
        self.assertEqual(len(self.pip_installs(runner)), 1)

    def venv_commands(self, runner):
        return [command for command in runner.commands if command[:3] == ("python3", "-m", "venv")]

    def test_system_site_packages_venv_is_created_with_flag(self):
        repo = dataclasses.replace(self.python_repo(), system_site_packages=True)
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, repo, self.repo_dir)
        venv = str(self.repo_dir / ".venv")
        self.assertEqual(self.venv_commands(runner), [("python3", "-m", "venv", "--system-site-packages", venv)])
        self.assertTrue(installer.venv_uses_system_site(self.repo_dir / ".venv"))

    def test_default_venv_has_no_flag(self):
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, self.python_repo(), self.repo_dir)
        self.assertEqual(self.venv_commands(runner), [("python3", "-m", "venv", str(self.repo_dir / ".venv"))])

    def test_turning_on_system_site_packages_updates_existing_venv_once(self):
        repo = self.python_repo()
        installer.install_repo_dependencies(RecordingRunner(), repo, self.repo_dir)
        self.assertFalse(installer.venv_uses_system_site(self.repo_dir / ".venv"))

        repo = dataclasses.replace(repo, system_site_packages=True)
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, repo, self.repo_dir)
        venv = str(self.repo_dir / ".venv")
        self.assertEqual(self.venv_commands(runner), [("python3", "-m", "venv", "--system-site-packages", venv)])
        self.assertEqual(len(self.pip_installs(runner)), 1)
        self.assertTrue(installer.venv_uses_system_site(self.repo_dir / ".venv"))

        # Nothing changed since, so the next run is skipped entirely.
        runner = RecordingRunner()
        installer.install_repo_dependencies(runner, repo, self.repo_dir)
        self.assertEqual(runner.commands, [])

    def test_one_failing_repo_does_not_stop_the_rest(self):
        repos = (
            Repository("demo", "unused", "", ""),
            Repository("broken", "https://example.invalid/broken.git", "", ""),
            Repository("fresh", "https://example.invalid/fresh.git", "", ""),
        )
        runner = RecordingRunner(fail={"broken"})
        with patch("tpa_tui.installer.selected_repositories", return_value=repos):
            failed = installer.clone_or_update_repositories(runner, self.workspace, shallow=True)
        self.assertEqual(failed, ["broken"])
        self.assertIn(
            ("git", "clone", "--depth", "1", "https://example.invalid/fresh.git", str(self.workspace / "fresh")),
            runner.commands,
        )


class LineMenuTests(unittest.TestCase):
    def run_menu(self, answer):
        with patch("builtins.input", return_value=answer), patch("builtins.print") as printed, patch(
            "tpa_tui.installer.clone_or_update_repositories", return_value=[]
        ) as repos, patch("tpa_tui.installer.install_everything", return_value=[]) as everything:
            installer.run_line_menu(dry_run=True)
        options = [call.args[0] for call in printed.call_args_list if call.args and call.args[0][:2] in {"1.", "6."}]
        return repos, everything, options

    def test_empty_answer_downloads_repositories(self):
        repos, everything, options = self.run_menu("")
        self.assertEqual(repos.call_count, 1)
        self.assertEqual(everything.call_count, 0)
        self.assertEqual(options, ["1. Download or update repositories (default)", "6. Install / update everything"])

    def test_install_everything_is_option_6(self):
        repos, everything, _ = self.run_menu("6")
        self.assertEqual((repos.call_count, everything.call_count), (0, 1))


class PlanTests(unittest.TestCase):
    def test_camp_plan_skips_editors_and_heavy(self):
        lines = []
        installer.print_plan(mode=RUN_MODES["camp"], log=lines.append)
        self.assertIn("Editors: skipped in this mode.", lines)
        self.assertNotIn("code", " ".join(lines))
        self.assertIn("  - sort-algo-visualizer (C++/Rust, heavy deps skipped)", lines)

    def test_dry_run_everything_runs_without_changes(self):
        lines = []
        with tempfile.TemporaryDirectory() as tmp, patch("tpa_tui.installer.apt_available", return_value=False):
            failed = installer.install_everything(dry_run=True, workspace=Path(tmp), mode=RUN_MODES["home"], log=lines.append)
            self.assertEqual(failed, [])
            self.assertTrue(any("git clone" in line for line in lines))
            self.assertTrue(lines[-1].startswith("Finished in"))


if __name__ == "__main__":
    unittest.main()
