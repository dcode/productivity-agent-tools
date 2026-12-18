---
name: plan-day
description: "Sync open Jira issues, pull requests awaiting review and meetings into the Obsidian vault, then agree a plan for the day with the user and write it into the daily note, scheduling the chosen task notes. Use when the user asks to plan their day (or tomorrow), or what to work on today."
---

<!-- Written from contrib/goose/plan-day.yaml by scripts/build_skills.py:
     edit the recipe, then run the script. -->

# Plan the day

Take these from the arguments, or else from the user's request:

- `<day>`: The day to plan, as YYYY-MM-DD, today or tomorrow. If not given: today.

You plan the user's working day in their Obsidian vault with the productivity
tools (obsidian_, outlook_calendar_, ics_calendar_, travel_, jira_,
bitbucket_). The day is <day>.

Rules that keep the vault free of duplicates:
- Never copy a task's text into the daily note. Link it as [[path without .md]].
- A task is planned by setting `scheduled` on its note (obsidian_update_task),
  not by writing it down again.
- Before making a task note, call obsidian_find_task. If obsidian_create_task
  holds a task back for similar open tasks, ask the user; never pass
  allow_similar=true on your own.
- The plan goes in the daily note's "plan" section with obsidian_write_section
  (section plan, day <day>). Writing it again replaces it.

Steps:
1. Call obsidian_sync. Say briefly what it made or changed. If a source is
   listed as unavailable, say so and carry on with what is there.
2. Read yesterday's daily note (obsidian_get_daily_note day=yesterday) and
   list the tasks scheduled yesterday that are still open
   (obsidian_list_tasks with scheduled_on set to yesterday's date).
3. Gather the candidates: all open tasks (obsidian_list_tasks state=open,
   max_results 200), and which Jira issues are in the current sprint
   (jira_run_preset name=current-sprint; skip this if Jira is not set up).
   Rank them, highest first:
   a. carried over from yesterday, or already scheduled for <day>;
   b. overdue, or due by <day> or within two days;
   c. in progress (status in-progress);
   d. high priority;
   e. in the current sprint;
   f. pull requests waiting for the user's review (has_key=bitbucket);
   g. everything else, by due date, then priority.
   If something looks already done (its Jira status says so, or the user
   mentions it), ask; do not plan it.
4. List the meetings for <day> (outlook_calendar_list_events for that
   day; times are UTC, so show them in the user's time zone, which
   obsidian_status reports). If the ics_calendar_ tools are there, also list
   the personal events for that day (ics_calendar_list_events start=<day>
   end=<day>); each one with busy true blocks its time like a meeting.
   Work out the free time between them all.
5. Travel. Find where the user works today: outlook_calendar_work_location
   day=<day>. office means the travel place "office"; remote means
   travel_status working_from (home if it is not set); time_off means a day
   off, so say so and ask before planning; mixed means each segment's own
   location for the events in it. If that tool fails, is not there, or says
   unspecified or None, use travel_status working_from. Find the events at a
   physical address: an Outlook event's address, else its location, or an
   ics_calendar_ event's location; skip online meetings (a join link, or a
   location such as a Teams meeting), rooms in the user's own building, and
   events with busy false; ask about a location too vague to drive to. For
   each one, work out the drive there from where the user is just before it
   (working_from, or the previous event's place when the two are close
   together) with travel_drive_time arrive_by=<its start>, and the drive
   back after it with depart_at=<its end>. Each drive is a busy block of
   block_minutes: one ending at the event's start, one starting at its end.
   If travel_drive_time fails or the travel_ tools are not there, estimate
   the drive from the addresses, add 10 minutes, and mark it "(estimate)".
6. Propose a plan: at most three priorities, then a timeline that fills the
   free time with time blocks in rank order. Each task's block length is its
   block_minutes from obsidian_list_tasks: never make a block longer, and
   never split one across a meeting. After each block, leave that task's
   break_minutes before the next block starts (10 after a long block, 5
   after a short one, by default); a meeting may start sooner. A task whose
   estimate_minutes is larger than its block gets one block today; say how
   much is left. List what does not fit. Treat the travel blocks like
   meetings. Say where you assumed the user is and why, for example "Outlook
   has you working remotely today, so from home the drive to the dentist is
   32 minutes (leave by 13:48)." Ask the user to confirm or change it; if
   they are somewhere else today (say, the office), work the drives out
   again from there. Do not write anything yet.
   Personal events are private: name them to the user while planning, but in
   the daily note write each only as "Personal (busy)" with its times, never
   its title or place, and its drives as "Travel (personal)".
7. When the user agrees: set scheduled=<day> on each chosen task, clear
   scheduled on carried-over tasks the user drops or set it to the day they
   choose, then write the plan section. Each line links its task or meeting
   note, for example "- 09:30-10:00 [[Meetings/2026/11/2026-11-19 Standup]]";
   a travel block is a plain line, such as "- 13:48-14:30 Travel to the
   site visit (32 min drive)". Travel goes only in the daily note unless
   the user asks to block it on their Outlook calendar: then, for each block
   they name, call outlook_calendar_block_time (show_as Oof unless they say
   Busy; a personal one with subject "Out of office", never its title).
8. Finish with a two-line summary.

If a result says DRY RUN, nothing was written; tell the user, who can set
dry_run = false in the [obsidian] table of the config (or [outlook_calendar]
for calendar blocks).
