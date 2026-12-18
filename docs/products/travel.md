# Driving times

Read-only driving times between your places (home, office) and your appointments,
so the agent can plan the drives into your day. It asks a routing service how
long a drive takes in the traffic expected when you will drive it, and when to
leave. If the service cannot be reached, the agent estimates the drive itself and
says that it is an estimate.

The routing service is the [Routes API](https://developers.google.com/maps/documentation/routes)
(`computeRoutes`), which takes addresses as written, so no separate geocoding is
needed. Each drive costs one or two requests.

## Setup

### Get an API key

In a Google Cloud project with billing set up, enable the **Routes API** and
create an API key, preferably restricted to that API. A day's planning makes a
handful of requests.

### Add the table

```toml
[travel]
working_from = "home"   # where you work unless you say otherwise; default: home

[travel.places]
home = "12 Elm St, Springfield, IL 62701"
office = "400 Center Ave, Springfield, IL 62701"
```

### Store the key

```bash
uv run productivity-agent-tools set-token travel
```

As with any token, an exported `TRAVEL_TOKEN`, a `token_cmd` or a
`token_env_file` entry is used before the keychain. The key is sent in a header,
never in the logged path, and the addresses only in the request body, which is
never logged.

### Check it

Run `doctor`; with two places it times the drive between the first two. Then
restart your agent to load the tools. The work network must reach
`routes.googleapis.com`.

## Tools

| Tool | What it does |
|---|---|
| `travel_status` | Your places, where you work from by default, the drive buffer |
| `travel_drive_time` | One drive between a place's name or an address and another: minutes in traffic, typical minutes, distance, and with `arrive_by` when to leave (`leave_by`, buffer included) |

`travel_drive_time` with `arrive_by` asks twice: once for the typical time, then
for the drive leaving that long before you must arrive, so the traffic is the
traffic of that hour. A time already past is timed in today's traffic now.

## In the day's plan

The `plan-day` skill:

1. Says where it assumes you are working today and why, such as "Outlook has you
   working remotely today, so from home the drive to the dentist is 32 minutes
   (leave by 13:48)". It reads the work location you set in Outlook with
   `outlook_calendar_work_location`: office means your `office` place, remote means
   `working_from`; without it, `working_from`. When it asks you to approve the
   plan, say if you are elsewhere and it works the drives out again.
2. Finds the events at a physical address, from Outlook (its `address`, else its
   location) and from the [personal calendar](ics_calendar.md). It skips online
   meetings, rooms in your own building and events marked free.
3. Adds a drive before and after each one as a busy block in the timeline.
4. Writes the drives into the daily note only. If you ask, it also blocks them on
   your Outlook calendar with `outlook_calendar_block_time`, as out of office
   (see [Outlook](outlook.md)). A drive to a personal event is written as
   "Travel (personal)" and blocked as "Out of office".

## Settings

`[travel]` keys, besides the [shared connection keys](../configuration.md):

| Key | Default | Meaning |
|---|---|---|
| `[travel.places]` | none | Your places, by name, with their addresses |
| `working_from` | `home` when there is a home | The place drives start from and end at unless you say otherwise |
| `buffer_minutes` | `10` | Added to each drive for parking and walking in |
| `traffic` | `true` | Time drives in the traffic expected when they are driven |
| `base_url` | the Routes API | The routing service's address |
