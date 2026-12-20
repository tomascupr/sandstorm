# Contributing to Sandstorm

## Set up the checkout

Use Python 3.11 or newer, [uv](https://docs.astral.sh/uv/) and Node 24.
Run these commands from the repository root. The test suite uses local
fixtures and service doubles. You can start without API keys or a Slack
workspace.

```bash
uv sync --locked --all-extras
uv run --no-sync ds demo
uv run --no-sync ds demo --prompt
```

The demo uses the [rollout example](examples/company-agent/README.md).
Keep its two bundled JSON files fictional. For live experiments, use a
separate [project directory](docs/getting-started.md) and keep `.env`,
run history and private examples out of commits.

`--no-sync` keeps the environment you just installed. After pulling
dependency changes, repeat the locked sync. For a smaller environment,
`uv sync --locked --extra dev` installs the development tools. Include
each optional extra you want to keep on the same command. Some tests
skip when their integration is absent.

Optional hooks run Ruff fixes and formatting on staged Python files.
Install them with `uv run --no-sync pre-commit install`.

## Check a change

Start with the tests closest to the behavior you changed. For example,
`uv run --no-sync pytest -q tests/test_cli_demo.py tests/test_cli_files.py`
checks the first-run demo and file delivery without creating a sandbox.

```bash
uv run --no-sync ruff check src/ tests/ build_template.py scripts/check_dashboard.py
uv run --no-sync ruff format --check src/ tests/ build_template.py scripts/check_dashboard.py
uv run --no-sync pyright src/sandstorm/
uv run --no-sync pytest -ra tests/
uv build --no-sources
```

[CI](.github/workflows/ci.yml) tests all extras on Python 3.11 through
3.15 and runs lint, formatting, type checks and the browser test on 3.14.
A separate 3.11 job tests the core setup, builds the source distribution
and wheel, then checks the installed wheel and its packaged assets.
Container checks cover Compose configurations, startup, health and
writable storage as a non-root user.

### Dashboard

With Chrome installed, run the same browser check as CI.

```bash
uv run --no-sync --with playwright==1.66.1 python scripts/check_dashboard.py
```

The script uses a temporary project and routes browser requests to a
local test app. It exercises unlocking, filtering, details, cancellation
and mobile layout. Append an output directory to save screenshots.
Set `BROWSER_CHANNEL=chromium` if you have Playwright's Chromium installed.

### TypeScript client

Use Node 24 and the pnpm version pinned in
[package.json](clients/typescript/package.json). The client is private
to this repository. Run the checks from its directory.

```bash
cd clients/typescript
pnpm install --frozen-lockfile
pnpm check
```

This type-checks the source, builds ESM and CommonJS with declarations,
then runs the stream and client tests.

## Submit a pull request

Create a focused branch from `main`. Keep commits scoped to one change
and use [Conventional Commits](https://www.conventionalcommits.org/),
for example `fix(cli): preserve generated reports`. Explain the problem,
the change and how you tested it. Link relevant issues and include a
screenshot or sample output for visible changes. Flag any skipped checks,
credential changes or migration steps.

For design questions, open a
[discussion](https://github.com/tomascupr/sandstorm/discussions).
For bugs, include a minimal reproduction in an
[issue](https://github.com/tomascupr/sandstorm/issues).
