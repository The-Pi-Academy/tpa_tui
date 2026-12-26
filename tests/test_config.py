import unittest
from pathlib import Path

from tpa_tui import config
from tpa_tui.config import CatalogError, expand, parse_catalog

CATALOG_TEXT = (Path(config.__file__).parent / config.CATALOG_FILE).read_text()


def broken(old: str, new: str) -> str:
    assert old in CATALOG_TEXT, old
    return CATALOG_TEXT.replace(old, new, 1)


class BundledCatalogTests(unittest.TestCase):
    def test_bundled_catalog_loads(self):
        self.assertEqual(config.WORKSPACE_NAME, "thepiacademy")
        self.assertEqual(len(config.REPOSITORIES), 11)
        sort = next(repo for repo in config.REPOSITORIES if repo.name == "sort-algo-visualizer")
        self.assertEqual(sort.setup_commands, (("cargo", "fetch"),))
        self.assertEqual(sort.setup_cwd, "rust")
        system_site = [repo.name for repo in config.REPOSITORIES if repo.system_site_packages]
        self.assertEqual(system_site, ["gpio-led-api"])

    def test_camp_projects_are_the_three_beginner_projects(self):
        self.assertEqual(
            [repo.name for repo in config.CAMP_REPOSITORIES],
            ["simple-website", "pizza-delivery-game", "turtle-race"],
        )
        self.assertEqual(len(config.OTHER_REPOSITORIES), 8)
        self.assertIn("object_detection_demo", [repo.name for repo in config.OTHER_REPOSITORIES])
        self.assertTrue(set(config.CAMP_REPOSITORIES).isdisjoint(config.OTHER_REPOSITORIES))

    def test_commands_expand_like_the_old_hardcoded_ones(self):
        self.assertEqual(
            config.command("list_installed", packages=("git", "nano")),
            ("dpkg-query", "-W", "-f=${Package} ${db:Status-Abbrev}\n", "git", "nano"),
        )
        self.assertEqual(
            config.command("git_clone", url="u", dest=Path("/w/r")),
            ("git", "clone", "--depth", "1", "u", "/w/r"),
        )
        self.assertIn("[arch=arm64 signed-by=", expand(config.VSCODE.setup[3], {"arch": "arm64"})[2])

    def test_find_repositories_ignores_case_and_keeps_catalog_names(self):
        found = config.find_repositories(["SENSEHAT-dice"])
        self.assertEqual([repo.name for repo in found], ["SenseHAT-dice"])


class ExpandTests(unittest.TestCase):
    def test_list_placeholder_becomes_separate_arguments(self):
        self.assertEqual(expand(("install", "{packages}"), {"packages": ["a", "b"]}), ("install", "a", "b"))

    def test_empty_list_placeholder_disappears(self):
        self.assertEqual(expand(("venv", "{system_site}", "x"), {"system_site": ()}), ("venv", "x"))

    def test_placeholder_inside_text(self):
        self.assertEqual(expand(("deb [arch={arch}]",), {"arch": "arm64"}), ("deb [arch=arm64]",))


class ValidationTests(unittest.TestCase):
    def assertCatalogError(self, text: str, message: str):
        with self.assertRaises(CatalogError) as caught:
            parse_catalog(text)
        self.assertIn(message, str(caught.exception))

    def test_typo_in_repository_key(self):
        self.assertCatalogError(broken("camp = true\n", "cmp = true\n"), "unknown key cmp")

    def test_unknown_placeholder(self):
        self.assertCatalogError(broken('"{package}"]', '"{pkg}"]'), "unknown placeholder pkg")

    def test_clone_command_no_longer_takes_a_shallow_placeholder(self):
        self.assertCatalogError(broken('"--depth", "1", "{url}"', '"{shallow}", "{url}"'), "unknown placeholder shallow")

    def test_missing_command(self):
        self.assertCatalogError(broken('git_pull = ["git", "pull", "--ff-only"]\n', ""), "missing git_pull")

    def test_wrong_type(self):
        self.assertCatalogError(broken("camp = true", 'camp = "yes"'), "expected true or false")

    def test_system_site_packages_must_be_true_or_false(self):
        self.assertCatalogError(
            broken("system_site_packages = true", 'system_site_packages = "yes"'), "gpio-led-api system_site_packages"
        )

    def test_at_least_one_project_must_be_in_the_camp_setup(self):
        self.assertCatalogError(CATALOG_TEXT.replace("camp = true\n", ""), "mark at least one project with camp = true")

    def test_old_run_modes_are_rejected_with_a_clear_message(self):
        self.assertCatalogError(CATALOG_TEXT + '\n[run_modes.camp]\nlabel = "x"\ndescription = "y"\n', "unknown key run_modes")

    def test_toml_syntax_error_names_the_file(self):
        self.assertCatalogError(CATALOG_TEXT + "\n[oops\n", "catalog.toml:")


if __name__ == "__main__":
    unittest.main()
