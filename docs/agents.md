# Agents

The server speaks MCP over stdio, so any MCP-capable agent can run it. This
repository is also an [Agent Plugins](https://agent-plugins.org/) package, which
Claude Code and Goose both install straight from GitHub: each gets the server and
three skills for the [daily workflow](workflow.md) (plan the day, prepare for a
meeting, wrap up the day). How the files fit together is in
[Development](development.md#plugins-and-skills).

The plugin starts the server with `uv`, from the versions pinned in `uv.lock`, so
it needs `uv` on the agent's `PATH`; uv fetches Python 3.14 itself if it is
missing. The first start builds the server's environment and can take a minute.
The plugin brings the server, not its settings: create the config and store your
tokens first ([getting started](getting-started.md), steps 2 and 3), and check
them with `doctor` from a checkout or with
`uvx --from git+https://github.com/dcode/productivity-agent-tools productivity-agent-tools doctor`.

Use the plugin or a registration from a checkout (`configure-agent`, below), not
both: the agent would be offered every tool twice.

## Claude Code

Install the plugin, then restart Claude Code:

```bash
claude plugin install productivity-agent-tools --marketplace dcode/productivity-agent-tools
```

Inside a session, `/plugin install productivity-agent-tools --marketplace
dcode/productivity-agent-tools` does the same. The repository is its own
marketplace, so `claude plugin update productivity-agent-tools` picks up a new
release once its version is bumped.

- The server shows in `/mcp` as `plugin:productivity-agent-tools:productivity`,
  and its tools as `mcp__plugin_productivity-agent-tools_productivity__<tool>`.
  If it shows as failed after the first start (the environment was still being
  built), reconnect it there.
- The skills run as `/productivity-agent-tools:plan-day [day]`,
  `/productivity-agent-tools:meeting-prep [meeting]` and
  `/productivity-agent-tools:wrap-day [day]`, or when you ask for one in your own
  words.
- The server's environment lives in the plugin's data folder
  (`~/.claude/plugins/data/`), so it survives updates.

Claude Code asks before each tool call unless you allow it, and writes stay
blocked until `dry_run` is off. To use a checkout instead of the plugin, register
its command by absolute path, for every project (`--scope user`):

```bash
claude mcp add --scope user productivity -- \
  /absolute/path/to/productivity-agent-tools/.venv/bin/productivity-agent-tools serve
```

## Goose

### As a plugin

Goose installs plugins from a git repository (checked with Goose 1.63.0, which
reads the top-level `plugin.json`, `skills/` and `.mcp.json`):

```bash
goose plugin install https://github.com/dcode/productivity-agent-tools.git
```

It is copied to `~/.agents/plugins/productivity-agent-tools/`, and Goose starts
the server as the extension `productivity-agent-tools:productivity`, with the
skills `productivity-agent-tools:plan-day`, `productivity-agent-tools:meeting-prep`
and `productivity-agent-tools:wrap-day`. The server's environment is built in a
`.venv` inside that folder on the first start. Update with
`goose plugin update productivity-agent-tools`; turn it off by adding its name to
`disabledPlugins` in `~/.config/goose/settings.json`.

Goose starts `uv` by name. If it cannot find it (an app opened from the Dock may
not see your shell's `PATH`), register the server from a checkout instead.

### From a checkout

Let the tool register itself:

```bash
uv run productivity-agent-tools configure-agent
```

This adds a `productivity` extension to `~/.config/goose/config.yaml` that starts
the server by the absolute path of the command in this checkout's environment,
so it does not depend on Goose's working directory or `PATH`. The rest of the
file, comments included, is kept, and the previous version is saved beside it as
`config.yaml.bak`. Running it again updates the entry in place. Restart Goose to
load it.

| Option | Effect |
|---|---|
| `--show` | Print the entry without changing any file |
| `--agent` | Agent to configure; `goose` is the default and the only one so far |
| `--name` | Extension name, `productivity` by default |
| `--config` | Start the server with a config file other than the default |
| `--agent-config` | Goose config file to edit, if it is not in the default place |

To do it by hand instead, add a stdio extension with `goose configure` (Add
Extension, Command-line Extension) or in `~/.config/goose/config.yaml`. Keep the
arguments in this order; `uv run` treats the first word after its own options as
the program to start:

```yaml
extensions:
  productivity:
    name: productivity
    type: stdio
    enabled: true
    cmd: uv
    args:
      - run
      - --directory
      - /absolute/path/to/productivity-agent-tools
      - productivity-agent-tools
      - serve
    timeout: 300
```

To allow writes for a session without changing the config, add `--no-dry-run`
after `serve` in the entry's `args`. Keep Goose's tool approval on so you see
each comment or transition before it is sent.

## Recipes and skills

`contrib/goose/` holds three recipes for the [daily workflow in
Obsidian](workflow.md): plan the day, prepare for a meeting, and wrap up the
day. Run one with `goose run --recipe contrib/goose/plan-day.yaml -s`.

The plugin's skills (`skills/<name>/SKILL.md`, in the Agent Skills format both
agents read) are written from these recipes by `scripts/build_skills.py`, so the
instructions have one source; see [Development](development.md#plugins-and-skills).

## What the agent is told

When the server starts it gives the agent short instructions for each
configured product: which tools change shared data and should be confirmed with
you first, what a `DRY RUN` result means, which markup each product uses (Jira
wiki markup, Markdown elsewhere), and what to do when a credential is rejected
or a sign-in has expired: stop, and ask you to run `set-token` or `login`.
