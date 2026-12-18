# Personal calendar (iCalendar feed)

Read-only events from a calendar published as a private iCalendar (`.ics`) feed,
such as a personal calendar that the work calendar cannot subscribe to. The agent
lists them beside the work calendar's meetings, so personal commitments block
time when it plans your day. Nothing is ever written to the feed.

The feed's **secret address** is the only credential: anyone who has it can read
the calendar. It is stored in the system keychain like a token, sent only to the
host in `base_url`, and never logged, shown to the agent or put in an error
message; those name the host alone.

## Setup

### Copy the secret address

In the calendar service's settings for the calendar you want, find its private
address in iCal format. In Google Calendar: **Settings**, the calendar under
**Settings for my calendars**, **Integrate calendar**, then **Secret address in
iCal format** (it ends in `/basic.ics`). Other services call it a private or
subscription link; a `webcal://` address works too.

### Add the table

```toml
[ics_calendar]
base_url = "https://calendar.google.com"   # the scheme and host of the address
```

`base_url` must be the scheme and host the address starts with. The table must
set its own: a top-level `base_url` belongs to another service.

### Store the address

```bash
uv run productivity-agent-tools set-token ics_calendar
```

Paste the address at the hidden prompt. As with any token, an exported
`ICS_CALENDAR_TOKEN`, a `token_cmd` or a `token_env_file` entry is used before
the keychain.

### Check it

Run `doctor`; it reads the feed and counts its events. Then restart your agent
to load the tools.

If the feed's host is unreachable from your network, `doctor` says so; if a
proxy re-signs its certificate, set `ca_bundle` in the table as for any product.

## Tools

| Tool | What it does |
|---|---|
| `ics_calendar_status` | Reads the feed: its host, the calendar's own name and time zone, how many events it holds, and where the address came from |
| `ics_calendar_list_events` | Events overlapping a range (default: the next seven days), recurring events expanded, canceled ones left out, earliest first |

Times come back in UTC, like the Outlook calendar's; all-day events have dates.
Each event says whether it is `busy`: an event marked free (as all-day events
often are) does not block time. A bare date in `start` or `end` is a whole day
in `time_zone`.

## Keeping it private

The agent is told that these events are private: to use them only to schedule
around, and never to copy their titles or places into work notes, issues, pages
or messages. The `plan-day` skill writes each one into the daily note as
"Personal (busy)" with its times, and the drive to one (see
[Driving times](travel.md)) as "Travel (personal)". The Obsidian sync makes no
meeting notes from the feed.

The titles still reach the model while it plans, as everything a tool returns
does. If that is not acceptable where you work, leave the table out.

## Settings

`[ics_calendar]` keys, besides the [shared connection keys](../configuration.md):

| Key | Default | Meaning |
|---|---|---|
| `base_url` | required | Scheme and host of the feed's address |
| `label` | `Personal` | What the tools call this calendar |
| `time_zone` | this computer's | IANA zone that bare dates in a request are read in |
| `default_max_results` | `50` | Events `ics_calendar_list_events` returns when the call names no limit (at most 200) |

## If the address stops working

Resetting the secret address in the calendar's settings makes the old one fail.
The tools then say the address was refused or not found; copy the new one and
run `set-token ics_calendar` again.
