# Contributing to GameSourceHub

[Français](CONTRIBUTING.md) · **English** · [Project](../README.en.md) · [Documentation](README.en.md)

## Set up an environment

Use a development copy kept apart from any instance data. Python 3.12 is the image's reference. From the repository root:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

A local run must point to a folder kept apart from any instance: `GSH_ROOT="$PWD/.local-state" uvicorn app.main:app --host 127.0.0.1 --port 8787`. Do not test on a production installation or run a reset there.

## Prepare a change

- Describe the defect, the expected behaviour and a reproducible case.
- Keep existing ids, links, data and settings; tell a user migration apart from rebuilding a derived index.
- Show the behaviour obtained and the needed safeguards on a real case. For a documentation-only change, check links, commands and rendering.
- For a source: cleaned public fixtures, bounded paging, explicit errors, provenance, and keeping the last valid result. Never commit cookies, passwords or key files.
- For a contract: additive compatibility, announced version, context/revision and a client example. Do not certify a payload or a runtime without matching evidence.

## Check and propose

Try the change on a separate instance. Check modified JavaScript with `node --check PATH.js`, and look at the interface on desktop and mobile if it changes. Docker/ARM64 checks, deployed-API checks and emulator checks must be reported apart from local trials.

A change proposal states the problem, the behaviour obtained, the important files, the checks actually run and the limits. Release archives contain only the sources, documentation and assets needed; leave out data, caches, environments, secrets and backups.

**Documentation in two languages.** Every document exists in French (`NAME.md`) and English (`NAME.en.md`), each with a link to the other at the top. Change both together: every twin must exist, link to the other and keep the same section headings. The console's English lives in `app/static/i18n_en.js`.

Administration tools for a particular server stay outside the application's sources.
