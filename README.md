# The Pi Academy Setup TUI

A terminal setup app for The Pi Academy coding camp machines running
Raspberry Pi OS 64-bit on Raspberry Pi 4s, with room for Raspberry Pi 5s later.

The installer downloads every public repository in the `The-Pi-Academy`
organization into `~/thepiacademy`, excluding this repository, which is stored
at `~/thepiacademy/tpa_tui`. It can also install VS Code, beginner-friendly
editors, and the standard system/Python/Java dependencies used by the projects.
The object detection demo is available as an optional install instead of a
default student-machine download.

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

**Interactive setup (TUI):** pick options with the arrow keys and run them
with Enter or Space.

```bash
python3 tpa.pyz
```

**Camp setup (recommended for camps):** one command that downloads or
updates the camp projects, installs the editors, and sets up standard
dependencies. It asks for the sudo password once at the start.

```bash
python3 tpa.pyz all --mode camp --include-editors
```

Add `--include-heavy` for the sort-algo-visualizer Rust/SDL setup. Preview
any command without changing the machine by replacing `all` with `plan`:

```bash
python3 tpa.pyz plan --mode camp --include-editors
```

The `tpa.pyz` command line accepts the same actions as `tpa-setup`
(`all`, `repos`, `deps`, `plan`, `menu`).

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
tpa-setup all --dry-run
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

## Run modes

The setup tool has three presets. Pick one with `TPA_MODE`, `--mode`, or press
`m` in the TUI (or `m` in the line-mode menu). The default is `camp`, the
thinnest setup; everything beyond it is opt-in.

| Mode | Use it when | What it does |
| --- | --- | --- |
| `camp` (default) | At a live camp on shared Wi-Fi | Updates repos (shallow clones), installs only missing apt packages, skips editors and heavy/optional projects. |
| `standard` | General setup, including editors | Repos, editors, and standard dependencies; only installs what is missing or changed. |
| `home` | On a good connection with time to spare | Refreshes apt and upgrades packages, includes heavy projects, and rebuilds every project's dependencies. |

```bash
curl -fsSL https://the-pi-academy.github.io/tpa_tui/install.sh | TPA_MODE=camp bash
tpa-setup all --mode camp
tpa-setup plan --mode home
```

`--include-heavy`, `--include-optional`, `--include-editors`, and
`--skip-editors` apply on top of the chosen mode. For example,
`--mode camp --include-editors` keeps camp's shallow clones and
missing-only installs but adds the editors. Optional projects such as
`object_detection_demo` are never part of a mode; install them with the
"Install Optional + Heavy Projects" action (option 4 in the line-mode menu) or
`--include-optional --include-heavy`.

In every mode, a repeat run is cheap: `apt-get update` only runs when a package
is actually missing (or in `home` mode), repositories update in parallel, and a
project's pip/Maven/Cargo setup is skipped when the repo has not changed since
its last successful setup (tracked in `.git/tpa-setup-deps`). A repository that
fails to update, for example because of local edits, is reported at the end
instead of stopping the whole run.

## GitHub Pages

The static Pages entry point lives in `docs/`. Configure GitHub Pages for this
repository to publish from the `main` branch and the `/docs` folder.

## Notes

- The default workspace is `~/thepiacademy`.
- Default installs target Raspberry Pi OS 64-bit.
- Python dependencies are installed into a `.venv` inside each project repo.
- Heavier dependency sets are opt-in from the CLI with `--include-heavy`.
- Optional projects such as `object_detection_demo` are opt-in with
  `--include-optional`; combine both flags for the full object-detection setup.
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
~/thepiacademy/tpa_tui/.venv/bin/tpa-setup all 2>&1 | tee ~/thepiacademy-install.log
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
