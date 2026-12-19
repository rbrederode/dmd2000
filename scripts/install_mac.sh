#!/usr/bin/env bash
# Run with the Bash shipped with macOS.
set -euo pipefail

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

[[ $(uname -s) == Darwin ]] || die "This installer requires macOS."
[[ $EUID -ne 0 ]] || die "Run this installer as your normal user without sudo."
cd "$(dirname "${BASH_SOURCE[0]}")/.."

version=3.12
if [[ -e .venv || -L .venv ]]; then
    [[ -f .venv/pyvenv.cfg && -f .venv/bin/activate && -x .venv/bin/python ]] ||
        die "Incomplete environment at $PWD/.venv. Move it aside before retrying."
    current=$(.venv/bin/python -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    [[ $current == "$version" ]] ||
        die "Expected a Python $version virtual environment at $PWD/.venv. Move it aside before retrying."
fi

# Homebrew may be installed before its shell setup has taken effect.
if ! command -v brew >/dev/null; then
    export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
fi
command -v brew >/dev/null || die "Install Homebrew from https://brew.sh/ and rerun this script."
git --version >/dev/null || die "Run xcode-select --install for Git and the command line tools."

for formula in "python@$version" "python-tk@$version" librtlsdr; do
    if ! brew list --versions "$formula" >/dev/null 2>&1; then
        brew install "$formula"
    fi
done

if [[ ! -d .venv ]]; then
    "$(brew --prefix "python@$version")/bin/python$version" -m venv .venv
fi

source .venv/bin/activate
[[ $(command -v python) == "$PWD/.venv/bin/python" ]] ||
    die "Activation failed. If you moved this checkout, move .venv aside and retry."
python --version
python -m pip install --upgrade pip
python -m pip install -r src/requirements.txt
python -m pip check

echo "Checking the local launcher without starting any apps..."
./launch --profile local --print-command tm001 web001
printf '\nDMD is ready. From the repository root, run\n\n  source .venv/bin/activate\n  ./launch --profile local tm001 web001\n'
