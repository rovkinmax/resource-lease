# Testing and packaging

## Automated checks

Install `requirements-dev.txt` in a virtual environment, then run:

```sh
python -m ruff check .
python -m unittest discover -s tests -p 'test_*.py' -v
```

Tests use fake SDK processes and isolated local state. They cover FIFO capacity,
receipt publication, private ADB, visible and headless launch arguments,
command fencing, expiry, cancellation and unverified cleanup. They do not
start an Android VM or prove that a desktop window opens.

## Build and check the packages

From a clean build directory:

```sh
python -m build
python -m twine check --strict dist/*.whl dist/*.tar.gz
python scripts/build-resource-lease-package --output dist/resource-lease.pyz

python -m venv .venv-installed
.venv-installed/bin/python -m pip install --no-deps dist/*.whl
python scripts/check-distribution \
  --python .venv-installed/bin/python \
  --zipapp dist/resource-lease.pyz
```

The distribution check runs outside the checkout. It exercises the installed
command, `python -m resourcelease`, and the zipapp. It verifies both the clean
Android lease lifecycle and rejection of retired commands without touching
old pool state. These commands do not publish or install on the host.

## Optional desktop check

Only with explicit host/device authorization, use a qualified SDK and account
configuration. Acquire a fresh lease with an already installed image as in
[the README](../README.md#lease-a-clean-emulator). Confirm a window opens,
renew the same receipt during operator interaction, and release it. Run a
second fresh lease with `--headless` to confirm the window is suppressed. In
both cases verify the exact device and terminal cleanup status. Do not reuse
an existing receipt or remove state to recover from an uncertain result.
