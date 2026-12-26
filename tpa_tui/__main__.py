import sys

INSTALLER_ACTIONS = {"camp", "install", "plan", "list", "menu"}


def run(argv: list[str] | None = None) -> int:
    """Entry point for `python3 tpa.pyz` and `python3 -m tpa_tui`.

    With no arguments (or only TUI options) the TUI starts. An installer action
    such as `plan`, `menu` or `all` runs the command-line installer instead.
    """
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in INSTALLER_ACTIONS:
        from .installer import main as installer_main

        return installer_main(argv)
    from .app import main as app_main

    app_main(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
