# The Pi Academy Setup TUI

A terminal setup app for The Pi Academy coding camp machines running
Raspberry Pi OS 64-bit on Raspberry Pi 4s, with room for Raspberry Pi 5s later.

The **camp setup** downloads the three camp projects (`simple-website`,
`pizza-delivery-game`, and `turtle-race`) into `~/thepiacademy`, installs their
dependencies, and installs VS Code and beginner-friendly editors. Every other
project in the `The-Pi-Academy` organization can be installed on request, one
or several at a time.

## Quick Start

The setup tool is one file, `tpa.pyz`, that bundles the TUI and its Python
dependencies. It only needs `python3`, which Raspberry Pi OS includes. It
installs `git` itself if that is missing.

### 1. Download the setup tool

Use `wget` (included on Raspberry Pi OS), a browser, or a USB stick:

```bash
wget https://github.com/The-Pi-Academy/tpa_tui/releases/latest/download/tpa.pyz
```

### 2. Run it

**Interactive setup (TUI):** move with the up/down arrow keys and check or
uncheck things with Enter or Space. Two options at the top turn dependencies and
editors on or off. Below them is every project; the three camp projects start
out checked. Check any others you want, then choose **Go** to install the
checked projects. **Go** has focus when the app starts, so pressing Enter right
away runs the camp setup. Shortcuts: `g` go, `p` plan, `q` quit.

```bash
python3 tpa.pyz
```

**Camp setup (recommended for camps):** one command that downloads or
updates the camp projects, installs the editors, and sets up the
dependencies. It asks for the sudo password once at the start.

```bash
python3 tpa.pyz camp
```

**Other projects:** list the names, then install the ones you want.

```bash
python3 tpa.pyz list
python3 tpa.pyz install database-dashboard digital-kiosk
```

Add `--skip-deps` to skip apt packages, virtual environments, and the
Maven/Cargo downloads, and `--skip-editors` to skip VS Code and the other
editors. They work with `camp` and `install`. Preview any command without
changing the machine by replacing `camp` or `install` with `plan`:

```bash
python3 tpa.pyz plan
python3 tpa.pyz plan database-dashboard --skip-editors
```

The `tpa.pyz` command line accepts the same actions as `tpa-setup`
(`camp`, `install`, `plan`, `list`, `menu`).

The older script installer (needs `curl`, creates a venv) still works:

```bash
curl -fsSL https://the-pi-academy.github.io/tpa_tui/install.sh | bash
```

To build `tpa.pyz` yourself (any machine with `python3` and `pip`):

```bash
scripts/build_pyz.sh   # writes dist/tpa.pyz
```

Pushing a tag such as `v0.1.0` builds it and attaches it to a GitHub Release.

For local development:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
tpa-tui
```

Preview the install plan without changing the machine:

```bash
tpa-setup plan
tpa-setup camp --dry-run
```

If a remote terminal renders the TUI but does not pass key presses through,
use the plain line-mode menu:

```bash
tpa-setup menu
```

The bootstrap script also launches the line-mode menu automatically when it
detects Kubernetes. To force it anywhere:

```bash
curl -fsSLo /tmp/tpa-install.sh https://raw.githubusercontent.com/The-Pi-Academy/tpa_tui/main/scripts/install.sh
TPA_SETUP_MODE=menu bash /tmp/tpa-install.sh
```

## What gets installed

Every install, from the camp setup or from a list of chosen projects, works the
same way:

1. **Editors** (unless skipped): VS Code, Thonny, Geany, Mousepad, and Nano.
2. **Dependencies** (unless skipped): the base apt packages and the apt packages
   each chosen project needs.
3. **Projects:** shallow clones (`--depth 1`) of new projects, and `git pull`
   for projects that are already downloaded.
4. **Project dependencies** (unless skipped): Python virtual environments with
   pip packages, and the Maven or Cargo downloads some projects need.

Apt only installs packages that are missing, and `apt-get update` only runs when
something is missing. A repeat run is cheap: repositories update in parallel, and
a project's pip/Maven/Cargo setup is skipped when the project has not changed
since its last successful setup (tracked in `.git/tpa-setup-deps`). A project
that fails to update, for example because of local edits, is reported at the end
instead of stopping the whole run.

The projects, packages, and commands live in `tpa_tui/catalog.toml`. A project
with `camp = true` is part of the camp setup; the rest are installed on request.

## GitHub Pages

The static Pages entry point lives in `docs/`. Configure GitHub Pages for this
repository to publish from the `main` branch and the `/docs` folder.

## Notes

- The default workspace is `~/thepiacademy`.
- Default installs target Raspberry Pi OS 64-bit.
- Python dependencies are installed into a `.venv` inside each project repo.
- `object_detection_demo` is meant for a Raspberry Pi 5; install it by name
  when you need it.
- Hardware-specific projects still require the matching Raspberry Pi hardware
  such as GPIO wiring or Sense HAT.

## Troubleshooting an installation failure

The TUI keeps the menu open when an install worker fails, shows the failed
command/error, and does not report completion for that operation. Read the
command output immediately above the error before retrying. Earlier successful
steps are not rolled back.

To capture a plain-text log on a Raspberry Pi, run this in Bash (this retries
the installation, including package installation and repository updates):

```bash
set -o pipefail
~/thepiacademy/tpa_tui/.venv/bin/tpa-setup camp 2>&1 | tee ~/thepiacademy-install.log
```

Include the failing command and preceding error output when reporting a problem,
along with `cat /etc/os-release`, `uname -m`, and `python3 --version`. Review the
log for personal information before sharing it.

## Tests

```bash
python -m unittest discover -s tests -v
```

Tests use Textual's headless test runner and mocked installer operations; they
do not install system packages or require Raspberry Pi hardware.
