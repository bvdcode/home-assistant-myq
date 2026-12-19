# Contributing

Contributions are welcome through GitHub issues and pull requests.

## Scope

This repository contains the Home Assistant entities, setup flow and update scheduling.
The [myqcloud](https://github.com/bvdcode/myqcloud) Python package handles myQ
authentication, device discovery, commands and push messages.
The [tendcam](https://github.com/bvdcode/tendcam) package handles TC camera
signaling, media transport, HTTP H.264 video and RTSP two-way audio.

Out of scope:

- custom panels, dashboard cards, or other frontend UI;
- dashboard layouts, automations, or other functionality better implemented
  using existing Home Assistant entities and services.

If you want to build UI on top of MyQ entities, please publish it as a
separate project (e.g. a HACS frontend plugin).

## Before you open a pull request

- For anything beyond a small bug fix, open an issue first and wait for
  agreement on the approach. Pull requests for new features without a
  prior discussion may be closed without review.
- Keep pull requests small and focused on one change.

## AI-assisted contributions

Using AI tools is fine. Submitting code you do not understand is not.

- You must understand every change in your pull request and be able to
  explain why it is written that way.
- Maintainers may ask questions about your code. If you cannot answer
  them yourself, the pull request will be closed.
- Disclose AI assistance in the pull request description.

## Development setup

Use Python 3.14 or newer and install the test dependencies:

```bash
python -m pip install -r requirements_test.txt
python scripts/bundle_libraries.py
```

The build copies the library revisions pinned in `pyproject.toml` into the integration.
Run `python scripts/bundle_libraries.py --local ..` to read the same commits from
sibling repositories. Change library code in its own repository and update the pin here.

Before opening a pull request, run:

```bash
ruff check .
ruff format --check .
mypy custom_components/myq tests scripts
pytest
```
