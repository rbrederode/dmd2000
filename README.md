# DMD2000

This repository contains the source code for the software to be deployed at the Alston Radio Telescope. The Alston Radio Telescope will be constructed during 2025-2026 as part of a MSc programme undertaken with the University of Lancashire. 

# Mission Statement

“To design, build and commission a radio telescope located at the teaching and public outreach facility of the Jeremiah Horrocks Institute that enables future generations of students to gain practical experience in observing and analysing radio frequency emissions from space. 

Observations of known radio sources are conducted to characterise the performance of the radio telescope and achieve a set of science goals.“

# Installation Instructions

## macOS

Install [Homebrew](https://brew.sh/) and the Xcode Command Line Tools
(`xcode-select --install`) if needed. From the repository root, run

```bash
bash scripts/install_mac.sh
```

The script installs missing Homebrew packages for Python 3.12, Tk and
RTL-SDR. It creates or reuses `.venv`, installs `src/requirements.txt`,
checks dependencies and previews the local launch commands. Rerun it after
requirements change. It leaves incompatible environments in place and exits.

Activate the environment in each new terminal before running DMD. For
example, to start Telescope Manager and the web server locally, run

```bash
source .venv/bin/activate
./launch --profile local tm001 web001
```

The local WEB launcher uses `WEBHOOK_SECRET` if set in the new Terminal
window. Otherwise it creates a private token on first use and reuses it
from `~/.local/share/dmd2000/web/local-webhook.key` (or `DMD_UI_STATE_DIR`).
Other profiles still require an explicit secret. For the [local console](http://127.0.0.1:8765/),
create your first administrator once with
`PYTHONPATH=src python -m web.users create --username admin --role admin`.

## Manual installation

With your Python environment active, run `python -m pip install -r src/requirements.txt`.

Shared Python packages live under `src/sdk`: `sdk.env` provides the application
runtime, `sdk.ipc` provides messaging and TCP transport, `sdk.models` defines
shared data contracts, and `sdk.util` contains shared helpers and command-line
utilities. Keep `src` on `PYTHONPATH` when
launching modules from the repository root. For example:

```bash
PYTHONPATH=src python -m sdk.util.hi4pi --lon 90 --lat 0
```

From `src`, the equivalent script command is
`python sdk/util/hi4pi.py --lon 90 --lat 0`. The root `./launch` and `./stop`
wrappers configure the Python path automatically.

## Documentation

- [Internet access: tunnels, application policies, console routes and SSH](docs/internet.md)

- [Observation Scheduling Tool (OST): calendar bookings, SQLite storage and test environments](docs/ost.md)

- [Offline observation editor: copy, move and delete archived SKY scans](docs/observation_editor.md)

- [Moonhut network: static Mac/Pi/MD01 addresses and iPhone internet sharing](src/config/rotation/scripts/observation_network.md)

- [Making releases: versions, changelog, testing, release branches and maintenance patches](docs/releasing.md)

- [Observation Processing Tool (OPT): usage, baseline subtraction, and longitude–velocity plots](docs/opt.md)

- [Terminal velocity: Threshold edge, Connected edge and Erfc wing fit](docs/terminal_velocity.md)

- [Authenticated local console and OPT workspace served by WEB](src/ui/frontend_prototype/README.md)

- [Web application: TCP configuration updates, commands, observation catalogue and authentication](docs/web_api.md)
