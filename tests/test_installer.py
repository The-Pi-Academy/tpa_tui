import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tpa_tui import installer
from tpa_tui.catalog import RUN_MODES, Repository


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
            python = Path(command[3]) / "bin" / "python"
            python.parent.mkdir(parents=True, exist_ok=True)
            python.touch()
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
