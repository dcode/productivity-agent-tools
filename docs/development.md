# Development

The design, the decisions behind it and what was rejected are in
[DESIGN.md](https://github.com/dcode/productivity-agent-tools/blob/main/docs/DESIGN.md);
what is done, what still needs checking against real servers, and what comes
next is in
[ROADMAP.md](https://github.com/dcode/productivity-agent-tools/blob/main/docs/ROADMAP.md).
Read the roadmap first when coming back to the project.

## Checks

Install the git hooks once after cloning:

```bash
uv run pre-commit install
```

The hooks lint and format Python (ruff), Markdown (rumdl) and TOML (taplo), and
type-check with ty. To run everything by hand:

```bash
uv run pre-commit run --all-files
uv run pytest
```

`pytest` measures branch coverage and fails below 100%: every line and branch
is covered, and a change that leaves one untested fails. Tests run against
fakes of each server (and a stand-in browser); nothing in them contacts a real
server.

`scripts/smoke-test.sh` is the opposite: it runs every tool once against your
real servers through `call`, read-only or in dry-run, and checks what comes back.
Copy `.env.example` to `.env` first for the values it needs (an issue key, a
repository).

## The documentation site

This site is built with [MkDocs](https://www.mkdocs.org/) and
[Material for MkDocs](https://squidfunk.github.io/mkdocs-material/) from
`docs/` and `mkdocs.yml`:

```bash
uv run --group docs mkdocs serve           # preview at http://127.0.0.1:8000
uv run --group docs mkdocs build --strict  # what CI runs
```

`DESIGN.md` and `ROADMAP.md` live in `docs/` but are left off the site: they
record facts about the deployment this was built against.

## How the code is laid out

Product modules never make HTTP calls themselves. They talk to an `ApiClient`
(a protocol in `api.py`: `get`, `get_text`, `query` for reads that must be
POSTed, `write`, `aclose`, plus `base_url` and `dry_run`), and each kind of
service has one adapter that implements it.
`HttpAdapter` in `transport.py` holds what every adapter shares: TLS trust,
extra cookies, dry-run, logging and connectivity errors. `AtlassianClient` in
`http.py`, `ServiceNowClient` in `servicenow/http.py` and `OutlookClient` in
`microsoft/outlook.py` add how their servers report results and failures.

An adapter is never handed a secret: it asks a credential provider
(`credentials.py`) for the authentication headers before every request: a fixed
bearer token for the Atlassian products, the stored browser session for
ServiceNow, and a renewed OAuth access token for Outlook. A new service with
different sign-in is a new adapter and a new product module; the existing
products do not change. Every adapter must honor `dry_run` in `write`.

The shared core is `transport.py`, `http.py`, `config.py`, `tokens.py`,
`keychain.py` (every read and write of the system keychain), `credentials.py`,
`browser.py` (the DevTools driver both browser sign-ins use),
`terminal.py` (reading a pasted line longer than a terminal's own limit) and
`products.py`. Each product lives in a sub-package (`jira/`, `bitbucket/`,
`confluence/`, `servicenow/`, `microsoft/` for the two Outlook products, and
`obsidian/`)
whose product module exposes a product object, listed under the
`productivity_agent_tools.products` entry-point group in `pyproject.toml`.
A product is one of two kinds. A `RemoteProduct` is served by an API: it has a
connection, a credential and an adapter; all but Obsidian are. A
`LocalProduct` works on local data, such as the Obsidian vault: its `open` builds
its client straight from its settings (a `LocalProductSettings`), with no
`base_url` or credential, and the `set-token` and `login` commands ignore it.
Nothing in the shared core names a product: `server.py`, `config.py` and the CLI
find them through the entry points. Tools that need two products at once are an
`Integration` (`links.py`), listed under `productivity_agent_tools.integrations`.
To add a product, write the sub-package, add its entry point, and run `uv sync`
so the entry point is installed. A product can also be a separate package:
[Writing a product plugin](contributing/plugin.md) builds one step by step, and
`examples/holidays-plugin/` is the tested result.

## Plugins and skills

The repository root is an [Agent Plugins](https://agent-plugins.org/specification)
1.0.0 package, the same layout as [dcode/skills](https://github.com/dcode/skills), and
also a Claude Code plugin and marketplace (see [Agents](agents.md)):

| File | Read by | What it holds |
|---|---|---|
| `plugin.json` | Agent Plugins clients, Goose | Name, version, description; checked against the published schema |
| `.claude-plugin/plugin.json` | Claude Code | A byte-identical copy of `plugin.json`: Claude Code reads only this one, and not through a symlink |
| `.claude-plugin/marketplace.json` | Claude Code | The repository as its own marketplace, with the plugin at `./`; its `version` matches `plugin.json` |
| `.claude-plugin/icon.png` | Claude Code | The logo at 1024 px; the listing does not accept SVG |
| `mcp.json` | Agent Plugins clients | The server, portably: `uv run --frozen --no-dev --quiet --project ${PLUGIN_ROOT} productivity-agent-tools serve`, its environment in `${PLUGIN_DATA}` |
| `.mcp.json` | Claude Code, Goose | The same command for agents that do not read `mcp.json` yet (below) |
| `skills/<name>/SKILL.md` | all | Agent Skills, written from the recipes in `contrib/goose/` |

Neither agent reads `mcp.json` yet (checked 2026-12-12 with Claude Code 2.1.346 and
Goose 1.63.0). Both read `.mcp.json` from a plugin's folder, but each expands only its
own variable when it loads it: Claude Code `${CLAUDE_PLUGIN_ROOT}` and
`${CLAUDE_PLUGIN_DATA}`, Goose `${PLUGIN_ROOT}`. Both also set those variables in the
server's environment, so `.mcp.json` runs a short `sh -c` script that reads whichever
is set (`$CLAUDE_PLUGIN_ROOT`, else `$PLUGIN_ROOT`; the data folder likewise, else uv's
`.venv` in the plugin's folder) and then runs the `mcp.json` command. The script has no
braces, so neither agent rewrites it. Outside a plugin, as a project server in this
checkout, it exits with a message. Once both agents read `mcp.json`, delete
`.mcp.json`.

Edit `plugin.json`, then copy it (a hook fails until the two match):

```bash
cp plugin.json .claude-plugin/plugin.json
```

The recipes are the one source of the daily-workflow instructions. After changing one,
write the skills again (a test fails until they match). Their frontmatter keeps to the
Agent Skills spec's keys, so parameters are described in the body:

```bash
uv run python scripts/build_skills.py
```

Pre-commit checks the package as dcode/skills does: `check-jsonschema` validates
`plugin.json`, its copy and `mcp.json` against the published schemas (it fetches them,
so it needs the network), `scripts/check_plugin_manifests.py` compares the copies and
versions, and `scripts/validate_skills.py` checks each skill's frontmatter, name, size
and links (both scripts copied from dcode/skills). `tests/test_plugins.py` runs the
last two as well, checks the version against `__version__`, and runs the `.mcp.json`
script as each agent would. `skills/` is left out of rumdl so the files stay exactly as
written. Check the Claude Code side with `claude plugin validate .`.

Also as in dcode/skills, codespell enforces American English, with
`.codespell-en-us.txt` (copied from there) for words its `en-GB_to_en-US` list
lacks. A spelling that comes from an outside system and must not change gets
`# codespell:ignore <word>` on its line; see DESIGN.md, Tooling and code style.

## Continuous integration

GitHub Actions runs on every pull request and on every push to `main`:

| Job | What it does |
|---|---|
| Lint, format and type-check | All pre-commit hooks: ruff, rumdl, taplo and ty |
| Test | The test suite with the coverage threshold, on Linux and macOS |
| Build | Builds the sdist and wheel, installs the wheel into a clean environment, and uploads both as an artifact |
| Docs | Builds this site with `--strict`, so a broken link fails the pull request |

A push to `main` that changes the docs also publishes the site to GitHub Pages.
Dependabot opens weekly pull requests for GitHub Actions and Python dependency
updates.

## Releasing

1. Bump the version: `hatch version minor` (or `patch`, `major`), set the same
   version in `plugin.json` and in the plugin's entry in
   `.claude-plugin/marketplace.json`, run `cp plugin.json .claude-plugin/plugin.json`
   (a test and a hook fail until all agree), then commit. Plugin users get the release
   once the manifests carry its version.
2. Once the release is on `main`, tag the commit where its code is complete,
   normally the last commit it landed with, with the version prefixed by `v`, and
   push the tag. The version string may have changed earlier in the branch; the
   tag marks working code, not the bump. A pull request merged by rebase gets new
   commit ids on `main`, so tag the commit there, not the one on the branch.

```bash
git tag v0.2.0 <commit-on-main> && git push origin v0.2.0
```

The release workflow checks that the tag matches `__version__`, runs the full
CI suite, and publishes a GitHub release with the sdist and wheel attached and
generated release notes. It does not publish to PyPI. A release is marked Latest
only when its tag is the newest version tag.

If a tag's release run fails or is canceled for a reason outside the code (a runner
that never started, say), publish the tag that is already pushed by starting the
workflow by hand from `main`. That tests, builds and publishes the tag's code with the
current workflow; re-running the old run would replay the workflow as it was at the tag.

```bash
gh workflow run release.yml --ref main -f tag=v0.11.0
```

## With hatch

The same checks are available as [hatch](https://hatch.pypa.io/) commands, which
manage their own environments:

| Command | What it runs |
|---|---|
| `hatch test` | The test suite with branch coverage and the 100% threshold |
| `hatch test -k name --no-cov` | A subset of tests, without the coverage threshold |
| `hatch fmt` | ruff lint (with fixes) and format, using this project's settings |
| `hatch fmt --check` | The same, reporting only |
| `hatch run types` | ty type check |
| `hatch run hooks` | Every pre-commit hook on all files |
| `hatch run check` | Hooks, then tests |
| `hatch run doctor` | The read-only connection check |
| `hatch run docs:serve` | Preview this site |
| `hatch run docs:build` | Build this site the way CI does |
| `hatch build` | Build the sdist and wheel into `dist/` |

Tool settings live in `pyproject.toml`, except taplo's, which it only reads from
`.taplo.toml`.
