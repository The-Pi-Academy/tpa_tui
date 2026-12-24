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
        self.assertEqual(config.DEFAULT_RUN_MODE, "camp")
        self.assertEqual(list(config.RUN_MODES), ["camp", "standard", "home"])
        self.assertEqual(len(config.REPOSITORIES), 10)
        self.assertEqual([repo.name for repo in config.OPTIONAL_REPOSITORIES], ["object_detection_demo"])
        sort = next(repo for repo in config.REPOSITORIES if repo.name == "sort-algo-visualizer")
        self.assertEqual(sort.setup_commands, (("cargo", "fetch"),))
        self.assertEqual(sort.setup_cwd, "rust")
        self.assertTrue(sort.heavy)
        system_site = [repo.name for repo in config.ALL_REPOSITORIES if repo.system_site_packages]
        self.assertEqual(system_site, ["gpio-led-api"])

    def test_commands_expand_like_the_old_hardcoded_ones(self):
        self.assertEqual(
            config.command("list_installed", packages=("git", "nano")),
            ("dpkg-query", "-W", "-f=${Package} ${db:Status-Abbrev}\n", "git", "nano"),
        )
        self.assertEqual(
            config.command("git_clone", shallow=(), url="u", dest=Path("/w/r")),
            ("git", "clone", "u", "/w/r"),
        )
        self.assertIn("[arch=arm64 signed-by=", expand(config.VSCODE.setup[3], {"arch": "arm64"})[2])


class ExpandTests(unittest.TestCase):
    def test_list_placeholder_becomes_separate_arguments(self):
        self.assertEqual(expand(("install", "{packages}"), {"packages": ["a", "b"]}), ("install", "a", "b"))

    def test_empty_list_placeholder_disappears(self):
        self.assertEqual(expand(("git", "{shallow}", "x"), {"shallow": ()}), ("git", "x"))

    def test_placeholder_inside_text(self):
        self.assertEqual(expand(("deb [arch={arch}]",), {"arch": "arm64"}), ("deb [arch=arm64]",))


class ValidationTests(unittest.TestCase):
    def assertCatalogError(self, text: str, message: str):
        with self.assertRaises(CatalogError) as caught:
            parse_catalog(text)
        self.assertIn(message, str(caught.exception))

    def test_typo_in_repository_key(self):
        self.assertCatalogError(broken("heavy = true\noptional", "hevy = true\noptional"), "unknown key hevy")

    def test_unknown_placeholder(self):
        self.assertCatalogError(broken('"{package}"]', '"{pkg}"]'), "unknown placeholder pkg")

    def test_missing_command(self):
        self.assertCatalogError(broken('git_pull = ["git", "pull", "--ff-only"]\n', ""), "missing git_pull")

    def test_wrong_type(self):
        self.assertCatalogError(broken("shallow_clone = true", 'shallow_clone = "yes"'), "expected true or false")

    def test_system_site_packages_must_be_true_or_false(self):
        self.assertCatalogError(
            broken("system_site_packages = true", 'system_site_packages = "yes"'), "gpio-led-api system_site_packages"
        )

    def test_default_mode_must_exist(self):
        self.assertCatalogError(broken('default_run_mode = "camp"', 'default_run_mode = "beach"'), "beach")

    def test_toml_syntax_error_names_the_file(self):
        self.assertCatalogError(CATALOG_TEXT + "\n[oops\n", "catalog.toml:")


if __name__ == "__main__":
    unittest.main()
