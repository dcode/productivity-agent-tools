# Outlook mail and calendar

Microsoft 365 mail and calendar over the Outlook REST API, read-only but for one
calendar write: blocking time (such as the drive to an appointment), which
`dry_run` holds back like every write. The two products share one Microsoft
sign-in.

This uses the Outlook REST API v2.0 and the refresh token of the organization's
webmail app, as a stopgap until a proper Microsoft Graph client is approved for
the tenant. See the
[roadmap](https://github.com/dcode/productivity-agent-tools/blob/main/docs/ROADMAP.md)
for the background.

## Setup

### Add the tables

For the DoD webmail tenant, copy them from
[`contrib/microsoft-dod.toml`](https://github.com/dcode/productivity-agent-tools/blob/main/contrib/microsoft-dod.toml).
For another tenant, fill in `[microsoft]` from
[`config.example.toml`](https://github.com/dcode/productivity-agent-tools/blob/main/config.example.toml):

```toml
[microsoft]   # how `login microsoft` signs in; not a served product
client_id = "<the sign-in app's client id>"
tenant = "<your tenant id, or organizations>"
authority = "login.microsoftonline.com"
origin = "<the webmail origin>"
redirect_uri = "<a registered redirect URI under that origin>"
scope = "<resource>/.default"
sign_in_hours = 18   # optional: your tenant's sign-in window

[group.microsoft]
base_url = "https://outlook.office365.com/api/v2.0"

[outlook_mail]
group = "microsoft"

[outlook_calendar]
group = "microsoft"
```

The Outlook host has no consent banner, so keep cookies meant for other hosts
out of its group. Remove either product's table to turn it off.

### Sign in

```bash
uv run productivity-agent-tools login microsoft
```

A Chrome (or Edge) window opens on a new, temporary profile, on the Microsoft
sign-in page. Sign in as you normally do, smart card included. When the sign-in
page hands back to webmail, the window closes by itself and the refresh token is
stored in the system keychain. `login outlook_mail` and `login outlook_calendar`
do the same.

If the window stays on a blank webmail page instead, the browser is not showing
its tabs to the tool. Chrome 159 and later do this when your organization's policy
turns developer tools off (`DeveloperToolsAvailability` is 2 on `chrome://policy`).
Copy the whole address from that page's address bar, paste it into the terminal and
press Enter. Do it straight away, because the code in the address expires within
minutes. The address is checked exactly as one read from a tab would be, so an
address from another sign-in is refused. Backspace does not edit what you paste; if
it went wrong, press Enter and paste again.

To have the window close by itself again, ask whoever manages the browser to add the
host of your `redirect_uri` to the `DeveloperToolsAvailabilityAllowlist` policy.

### Check it

Run `doctor`, then restart your agent to load the tools.

### Settings

`[microsoft]` keys:

| Key | Default | Meaning |
|---|---|---|
| `client_id`, `tenant`, `authority`, `origin`, `redirect_uri`, `scope` | required | The OAuth client the browser signs in as; not secret |
| `sign_in_hours` | none | How long the tenant lets one sign-in be renewed, so the status tools can say when to sign in again |
| `browser` | Chrome, then Edge | Browser `login microsoft` starts |
| `login_timeout_seconds` | `300` | How long `login microsoft` waits |
| `login_hint` | none | Account pre-filled on the sign-in page, so you only press Enter and pick your certificate |

`[outlook_mail]` and `[outlook_calendar]` keys, besides the
[shared connection keys](../configuration.md):

| Key | Default | Meaning |
|---|---|---|
| `default_max_results` | `25` | Items a list or search tool returns when the call names no limit |
| `gateway_url` | `/outlookgatewayb2/graphql` on `base_url`'s host | Calendar only: the Outlook web app's GraphQL gateway, which `outlook_calendar_work_location` reads |

## How long a sign-in lasts

The tools renew their access token silently for as long as the tenant's sign-in
window allows (about 18 hours on the DoD tenant). After that an `outlook_` tool
says the sign-in has expired; run `login microsoft` again, typically once each
morning. A running server picks up the new sign-in at its next hourly
access-token renewal, without a restart.

The current access token is kept in the keychain with the sign-in, so separate
runs of `call` within its hour reuse it instead of each asking Microsoft for a
new one. A renewal that cannot reach Microsoft is tried once more before it
fails.

To see when you signed in and when to sign in again, ask your agent (it calls
`outlook_mail_status`), or run `call outlook_mail_status`. The estimate needs
`sign_in_hours`. The status is read from the keychain each time, so it reflects a
sign-in done while the server runs.

If the browser sign-in cannot run, `set-token microsoft` stores a refresh token
you captured by hand: pasted at a hidden prompt, or `--from-response token.json`
for the token response saved from the browser's developer tools.

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `outlook_mail_status` | read | Who is signed in, when, and until about when the sign-in lasts |
| `outlook_mail_list_messages` | read | Messages newest first, optionally only unread |
| `outlook_mail_search_messages` | read | Outlook's own relevance search across subject, sender and body |
| `outlook_mail_query_messages` | read | OData query (`filter`, `select`, `orderby`, ...), such as a lookup by Message-ID |
| `outlook_mail_get_message` | read | One message with recipients and its body as text |
| `outlook_mail_get_message_headers` | read | A message's internet headers (Received, Authentication-Results, List-Unsubscribe, ...) |
| `outlook_calendar_status` | read | Who is signed in, when, and until about when the sign-in lasts |
| `outlook_calendar_list_calendars` | read | Your calendars, with their ids |
| `outlook_calendar_list_events` | read | Events in a date range (default the next seven days), recurrences expanded, times in UTC, each with its `ical_uid`, series, your response and join link |
| `outlook_calendar_query_events` | read | OData query over events (recurring meetings as one series) |
| `outlook_calendar_get_event` | read | One event with attendees, their responses and the body as text |
| `outlook_calendar_work_location` | read | Where you work on a day (office, remote, time off), from your working hours in Outlook |
| `outlook_calendar_block_time` | write | A private block with no attendees (so nobody is invited), shown as out of office or busy; skipped when the same block is already there |

Each event also carries its location's street `address`, when Outlook has one,
for working out [driving times](travel.md).

### Work location

`outlook_calendar_work_location` reads the work location you set on your working
hours in Outlook (the "Office" or "Remote" webmail shows on the calendar), for a
day: `office`, `remote`, `time_off`, `unspecified`, or `mixed` when the day is
split, with each segment's times. The `plan-day` skill uses it to choose where
drives start (see [Travel](travel.md)).

Outlook REST v2.0 has no such resource, so this is the one call that goes to the
Outlook web app's GraphQL gateway (`/outlookgatewayb2/graphql` on the server),
with the same sign-in and token, sending the web app's own `WorkingHours`
query. If your web app is on another host, set `gateway_url` in
`[outlook_calendar]` to the address your browser uses for that gateway; the
token is sent there.

### Blocking time

The agent uses `outlook_calendar_block_time` only when you ask for a block on your
calendar; the `plan-day` skill puts drives in the daily note otherwise. While
`dry_run` is on (the default) it shows the event it would create. To let it
write, turn writes on for the calendar alone:

```toml
[outlook_calendar]
group = "microsoft"
dry_run = false
```

## OData queries

`outlook_mail_query_messages` and `outlook_calendar_query_events` take OData
query options (`filter`, `select`, `orderby`, `expand`, `top`, `skip`, `count`)
and pass them to the API as written, read-only. To find a message by its
`Message-ID` header:

```bash
uv run productivity-agent-tools call outlook_mail_query_messages \
  "filter=InternetMessageId eq '<abc123@mail.example.com>'" \
  select=Subject,ReceivedDateTime,From,Id
```

- Results use the API's PascalCase property names, so a name seen in a result
  can go straight into the next filter; options accept PascalCase or
  Graph-style camelCase.
- Without `select`, a compact set of fields comes back (no bodies, no headers).
  Long text values are cut at `max_chars`, and the result says how many were.
- Page with `skip`: each result gives `next_skip` when there is more. `count=true`
  adds the total.
- Header contents (`Authentication-Results`, `List-Unsubscribe`) cannot be
  filtered on, but `select=Subject,InternetMessageHeaders` returns the full
  header set for a whole page of messages to read through.
- The event query reads events themselves, so a recurring meeting is one series;
  `outlook_calendar_list_events` is the one for "what is on my calendar".

## How the sign-in works

It collects no cookies. The window opens on the sign-in page with a one-time
PKCE challenge whose secret half never leaves this process. When you are in, the
sign-in page sends the tab to webmail's redirect address with a one-time code;
`login` reads that address from the browser's tab list (without attaching to
the page), redeems the code itself, and keeps the refresh token that comes back.
The code is useless to anyone without that secret half.
