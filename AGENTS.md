# productivity-agent-tools

An MCP server that gives an AI agent typed tools for daily work: Jira, Bitbucket and
Confluence (Data Center), ServiceNow, Outlook mail and calendar, and an Obsidian vault. It
is also an Agent Plugins package that Claude Code and Goose install from GitHub.

## Start here

1. Read [docs/ROADMAP.md](docs/ROADMAP.md): where things stand, what is next, and what is
   waiting on a check against a real server or a decision from the user.
2. Read the relevant part of [docs/DESIGN.md](docs/DESIGN.md) before changing how something
   works. [docs/development.md](docs/development.md) has the code layout, CI, the docs
   site, the plugin files and releasing.

## Rules

- Update `docs/ROADMAP.md` (including "Last updated") in the same commit as the work it
  describes. A new decision, and the reason for it, goes in `docs/DESIGN.md`.

- Before every commit both must pass:

  ```bash
  uv run pre-commit run --all-files
  ```

  ```bash
  uv run pytest
  ```

- Every behavior change comes with a test. Branch coverage must stay at 100%. Tests never
  contact a real server; they use fakes of each one.

- Strict typing: annotate everything, `X | None` not `Optional`, built-in generics. ty
  warnings are errors. `async` for I/O. Google-style docstrings on every module and public
  object.

- Product code never names another product and never makes HTTP calls itself: it talks to
  an `ApiClient` adapter, found through entry points (see docs/development.md).

- Writes stay behind `dry_run`, and every adapter honors it.

- Add dependencies with `uv add` / `uv add --dev`; never edit `uv.lock` by hand.

- Conventional commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`, `build:`,
  `ci:`).

- American English, enforced by codespell (`en-GB_to_en-US` plus `.codespell-en-us.txt`).
  Never respell a value read from or written to an outside system (a note property, an API
  state or key, a TaskNotes status): mark its line `# codespell:ignore <word>`, or add a
  word that is only ever such a value to `--ignore-words-list` with a comment.

- Never commit secrets, real hostnames, account details, or anything that names the
  organization this runs in; describe the environment in generic terms, and keep real
  values in untracked files (`.env`, `config.toml`).

## Plugin packaging

- The root is an [Agent Plugins](https://agent-plugins.org/specification) 1.0.0 package,
  laid out as in [dcode/skills](https://github.com/dcode/skills): `plugin.json`, `mcp.json`
  and `skills/`. pre-commit checks both JSON files against the published schemas.
- `.claude-plugin/plugin.json` is a byte-identical copy of `plugin.json`. Edit
  `plugin.json`, then `cp plugin.json .claude-plugin/plugin.json`; the
  `check-plugin-manifests` hook fails if they differ or if the marketplace entry's
  `version` does not match.
- `.mcp.json` is a bridge for agents that do not read `mcp.json` yet; keep its command the
  same as `mcp.json`'s. Why it is a shell script: docs/development.md, Plugins and skills.
- `skills/` is generated. Edit the recipe in `contrib/goose/`, then run
  `uv run python scripts/build_skills.py`. Frontmatter keeps to the Agent Skills spec's
  keys (`scripts/validate_skills.py` checks), and descriptions end with `Use when ...`.
- Check Claude Code's view with `claude plugin validate .`.

## Commands

| Task | Command |
|---|---|
| Install / sync | `uv sync` |
| All hooks | `uv run pre-commit run --all-files` |
| Tests with coverage | `uv run pytest` |
| One test, no coverage gate | `uv run pytest -k name --no-cov` |
| Type check | `uv run ty check` |
| Hooks then tests | `hatch run check` |
| Docs site | `hatch run docs:serve` (build as CI does: `hatch run docs:build`) |
| Write the skills | `uv run python scripts/build_skills.py` |
| Check the plugin | `claude plugin validate .` |
| Release | see docs/development.md, Releasing (bump `__version__`, `plugin.json` and the marketplace entry) |
