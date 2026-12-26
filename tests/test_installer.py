import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dataclasses

from tpa_tui import installer
from tpa_tui.config import CAMP_REPOSITORIES, OTHER_REPOSITORIES, Repository, Selection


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


class SelectionTests(unittest.TestCase):
    def test_camp_selection_is_the_camp_projects_with_everything_on(self):
        selection = installer.camp_selection()
        self.assertEqual(selection.repos, CAMP_REPOSITORIES)
        self.assertEqual([repo.name for repo in selection.repos], ["simple-website", "pizza-delivery-game", "turtle-race"])
        self.assertTrue(selection.dependencies)
        self.assertTrue(selection.editors)

    def test_camp_selection_can_skip_dependencies_and_editors(self):
        selection = installer.camp_selection(dependencies=False, editors=False)
        self.assertFalse(selection.dependencies)
        self.assertFalse(selection.editors)

    def test_projects_are_found_by_name_ignoring_case(self):
        found = installer.find_repositories(["sensehat-DICE", "database-dashboard", "sensehat-dice"])
        self.assertEqual([repo.name for repo in found], ["SenseHAT-dice", "database-dashboard"])

    def test_unknown_project_lists_the_valid_names(self):
        with self.assertRaises(ValueError) as caught:
            installer.find_repositories(["beach"])
        self.assertIn("'beach'", str(caught.exception))
        self.assertIn("database-dashboard", str(caught.exception))

    def test_project_choices_accept_numbers_and_names(self):
        chosen = installer.parse_project_choices("1, 3 less-simple-website")
        self.assertEqual(chosen, (OTHER_REPOSITORIES[0], OTHER_REPOSITORIES[2], installer.find_repositories(["less-simple-website"])[0]))

    def test_project_number_out_of_range(self):
        with self.assertRaises(ValueError):
            installer.parse_project_choices(str(len(OTHER_REPOSITORIES) + 1))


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

    def test_skipping_dependencies_and_editors_runs_no_apt(self, *_):
        runner = RecordingRunner()
        with patch("tpa_tui.installer.installed_apt_packages", return_value=set()):
            installer.install_system_packages(runner, installer.camp_selection(dependencies=False, editors=False))
        self.assertEqual(runner.commands, [])

    def test_dependencies_without_editors_installs_project_packages_only(self, *_):
        runner = RecordingRunner()
        selection = Selection(installer.find_repositories(["database-dashboard"]), dependencies=True, editors=False)
        with patch("tpa_tui.installer.installed_apt_packages", return_value=set()):
            installer.install_system_packages(runner, selection)
        install = [command for command in runner.commands if command[:4] == ("sudo", "apt-get", "install", "-y")]
        self.assertEqual(len(install), 1)
        self.assertIn("openjdk-17-jdk", install[0])
        self.assertIn("maven", install[0])
        self.assertNotIn("thonny", install[0])

    def test_editors_without_dependencies_installs_only_the_editors(self, *_):
        runner = RecordingRunner()
        selection = Selection(installer.find_repositories(["database-dashboard"]), dependencies=False, editors=True)
        with patch("tpa_tui.installer.installed_apt_packages", return_value=set()):
            installer.install_system_packages(runner, selection)
        self.assertEqual(
            runner.commands,
            [
                ("sudo", "apt-get", "update"),
                ("sudo", "apt-get", "install", "-y", "code", "thonny", "geany", "mousepad", "nano"),
            ],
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

    def test_clones_are_always_shallow_and_existing_projects_are_pulled(self):
        repos = (
            Repository("demo", "unused", "", ""),
            Repository("fresh", "https://example.invalid/fresh.git", "", ""),
        )
        runner = RecordingRunner()
        failed = installer.clone_or_update_repositories(runner, repos, self.workspace)
        self.assertEqual(failed, [])
        self.assertIn(("git", "pull", "--ff-only"), runner.commands)
        self.assertIn(
            ("git", "clone", "--depth", "1", "https://example.invalid/fresh.git", str(self.workspace / "fresh")),
            runner.commands,
        )

    def test_one_failing_repo_does_not_stop_the_rest(self):
        repos = (
            Repository("demo", "unused", "", ""),
            Repository("broken", "https://example.invalid/broken.git", "", ""),
            Repository("fresh", "https://example.invalid/fresh.git", "", ""),
        )
        runner = RecordingRunner(fail={"broken"})
        failed = installer.clone_or_update_repositories(runner, repos, self.workspace)
        self.assertEqual(failed, ["broken"])
        self.assertIn(
            ("git", "clone", "--depth", "1", "https://example.invalid/fresh.git", str(self.workspace / "fresh")),
            runner.commands,
        )

    def test_only_selected_projects_get_dependency_setup(self):
        other = Repository("other", "unused", "", "", setup_commands=(("true",),))
        (self.workspace / "other").mkdir()
        runner = RecordingRunner()
        failed = installer.install_project_dependencies(runner, (other,), self.workspace)
        self.assertEqual(failed, [])
        self.assertEqual(runner.commands, [("true",)])
        # A selected project that is not downloaded is skipped with a message.
        missing = Repository("missing", "unused", "", "", setup_commands=(("true",),))
        runner = RecordingRunner()
        installer.install_project_dependencies(runner, (missing,), self.workspace)
        self.assertEqual(runner.commands, [])
        self.assertIn("Skipping dependency setup for missing: repository is not downloaded yet.", runner.lines)


class PlanTests(unittest.TestCase):
    def plan(self, selection=None):
        lines = []
        installer.print_plan(selection, log=lines.append)
        return lines

    def test_default_plan_is_the_camp_setup(self):
        lines = self.plan()
        self.assertIn("  - simple-website (HTML)", lines)
        self.assertIn("  - turtle-race (Python/Turtle)", lines)
        self.assertNotIn("  - database-dashboard (Java/Maven)", lines)
        self.assertIn("  - pizza-delivery-game: game/requirements.txt", lines)
        self.assertTrue(any(line.startswith("Editors (only missing ones are installed): code,") for line in lines))

    def test_plan_for_chosen_projects_without_dependencies_or_editors(self):
        selection = Selection(installer.find_repositories(["database-dashboard"]), dependencies=False, editors=False)
        lines = self.plan(selection)
        self.assertIn("  - database-dashboard (Java/Maven)", lines)
        self.assertIn("Dependencies: skipped.", lines)
        self.assertIn("Editors: skipped.", lines)
        self.assertFalse(any(line.startswith("Apt packages") for line in lines))

    def test_dry_run_install_changes_nothing(self):
        lines = []
        with tempfile.TemporaryDirectory() as tmp, patch("tpa_tui.installer.apt_available", return_value=False):
            failed = installer.install_selection(installer.camp_selection(), dry_run=True, workspace=Path(tmp), log=lines.append)
            self.assertEqual(failed, [])
            self.assertEqual(len([line for line in lines if "git clone" in line]), 3)
            self.assertFalse(any((Path(tmp) / repo.name).exists() for repo in CAMP_REPOSITORIES))
            self.assertTrue(lines[-1].startswith("Finished in"))


class CommandLineTests(unittest.TestCase):
    def run_main(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = installer.main(list(argv))
        return code, output.getvalue().splitlines()

    def fails_to_parse(self, *argv):
        with patch("sys.stderr", new_callable=io.StringIO) as stderr, self.assertRaises(SystemExit) as caught:
            installer.main(list(argv))
        self.assertEqual(caught.exception.code, 2)
        return stderr.getvalue()

    def dry_run_camp(self, *argv):
        with tempfile.TemporaryDirectory() as tmp, patch.object(installer, "apt_available", return_value=True), patch.object(
            installer, "installed_apt_packages", return_value=set()
        ), patch.object(installer, "apt_package_available", return_value=True), patch.object(
            installer, "authenticate_sudo", side_effect=AssertionError("a dry run must not ask for sudo")
        ):
            return self.run_main(*argv, "--dry-run", "--workspace", tmp)

    def test_plan_defaults_to_the_camp_setup(self):
        code, lines = self.run_main("plan")
        self.assertEqual(code, 0)
        self.assertIn("  - simple-website (HTML)", lines)
        self.assertNotIn("  - gpio-buttons (Python/GPIO)", lines)

    def test_plan_for_named_projects_honours_the_skip_flags(self):
        code, lines = self.run_main("plan", "database-dashboard", "--skip-editors")
        self.assertEqual(code, 0)
        self.assertIn("  - database-dashboard (Java/Maven)", lines)
        self.assertIn("Editors: skipped.", lines)
        self.assertIn("  - database-dashboard: mvn -q dependency:go-offline", lines)

    def test_skip_deps_plan_has_no_apt_packages(self):
        _, lines = self.run_main("plan", "--skip-deps")
        self.assertIn("Dependencies: skipped.", lines)
        self.assertFalse(any(line.startswith("Apt packages") for line in lines))
        self.assertTrue(any(line.startswith("Editors (only missing") for line in lines))

    def test_list_shows_camp_and_other_projects(self):
        code, lines = self.run_main("list")
        text = "\n".join(lines)
        self.assertEqual(code, 0)
        self.assertLess(text.index("turtle-race"), text.index("Other projects"))
        self.assertGreater(text.index("database-dashboard"), text.index("Other projects"))

    def test_camp_installs_camp_projects_dependencies_and_editors_with_shallow_clones(self):
        code, lines = self.dry_run_camp("camp")
        self.assertEqual(code, 0)
        clones = [line for line in lines if "git clone" in line]
        self.assertEqual(len(clones), 3)
        self.assertTrue(all("--depth 1" in line for line in clones))
        self.assertTrue(any(line.startswith("$ sudo apt-get install -y code thonny geany mousepad nano") for line in lines))
        self.assertTrue(any("python3-tk" in line for line in lines if line.startswith("$ sudo apt-get install")))
        self.assertFalse(any("openjdk" in line for line in lines))

    def test_no_action_means_camp(self):
        _, lines = self.dry_run_camp()
        self.assertEqual(len([line for line in lines if "git clone" in line]), 3)

    def test_install_named_projects_without_dependencies_or_editors_only_clones(self):
        code, lines = self.dry_run_camp("install", "digital-kiosk", "gpio-buttons", "--skip-deps", "--skip-editors")
        self.assertEqual(code, 0)
        self.assertEqual(len([line for line in lines if "git clone" in line]), 2)
        self.assertFalse(any("apt-get" in line for line in lines))

    def test_install_named_projects_installs_their_packages(self):
        _, lines = self.dry_run_camp("install", "database-dashboard", "--skip-editors")
        self.assertTrue(any("openjdk-17-jdk" in line and "maven" in line for line in lines))
        self.assertFalse(any("thonny" in line for line in lines))

    def test_install_needs_a_project(self):
        self.assertIn("at least one project", self.fails_to_parse("install"))

    def test_unknown_project_is_an_error_listing_choices(self):
        message = self.fails_to_parse("install", "beach")
        self.assertIn("Unknown project 'beach'", message)
        self.assertIn("database-dashboard", message)

    def test_camp_does_not_take_project_names(self):
        self.assertIn("does not take project names", self.fails_to_parse("camp", "digital-kiosk"))

    def test_old_mode_options_are_gone(self):
        self.fails_to_parse("camp", "--mode", "camp")
        self.fails_to_parse("camp", "--include-editors")


class LineMenuTests(unittest.TestCase):
    def run_menu(self, *answers):
        output = io.StringIO()
        with patch("builtins.input", side_effect=list(answers)), contextlib.redirect_stdout(output), patch(
            "tpa_tui.installer.install_selection", return_value=[]
        ) as install:
            code = installer.run_line_menu(dry_run=True)
        return code, install, output.getvalue()

    def test_empty_answer_runs_the_camp_setup(self):
        code, install, output = self.run_menu("")
        self.assertEqual(code, 0)
        selection = install.call_args.args[0]
        self.assertEqual(selection.repos, CAMP_REPOSITORIES)
        self.assertTrue(selection.dependencies and selection.editors)
        self.assertIn("1. At camp setup: simple-website, pizza-delivery-game, turtle-race (default)", output)

    def test_toggling_dependencies_and_editors_applies_to_the_install(self):
        _, install, output = self.run_menu("d", "e", "")
        selection = install.call_args.args[0]
        self.assertFalse(selection.dependencies)
        self.assertFalse(selection.editors)
        self.assertIn("Install dependencies: no    Install editors: no", output)

    def test_other_projects_can_be_chosen_by_number_and_name(self):
        _, install, _ = self.run_menu("2", "1, 3 less-simple-website")
        names = [repo.name for repo in install.call_args.args[0].repos]
        self.assertEqual(names, ["sort-algo-visualizer", "digital-kiosk", "less-simple-website"])

    def test_bad_project_choice_installs_nothing_and_returns_to_the_menu(self):
        code, install, output = self.run_menu("2", "beach", "q")
        self.assertEqual(code, 0)
        self.assertEqual(install.call_count, 0)
        self.assertIn("Unknown project 'beach'", output)

    def test_blank_project_choice_goes_back(self):
        _, install, _ = self.run_menu("2", "", "q")
        self.assertEqual(install.call_count, 0)

    def test_plan_option_does_not_install(self):
        _, install, output = self.run_menu("3", "q")
        self.assertEqual(install.call_count, 0)
        self.assertIn("simple-website (HTML)", output)


if __name__ == "__main__":
    unittest.main()
