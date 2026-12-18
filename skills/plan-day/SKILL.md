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
tools (obsidian_, outlook_calendar_, ics_calendar_, jira_, bitbucket_). The day
is <day>.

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
5. Propose a plan: at most three priorities, then a timeline that fills the
   free time with time blocks in rank order. Each task's block length is its
   block_minutes from obsidian_list_tasks: never make a block longer, and
   never split one across a meeting. After each block, leave that task's
   break_minutes before the next block starts (10 after a long block, 5 after
   a short one, by default); a meeting may start sooner. A task
   whose estimate_minutes is larger than its block gets one block today; say
   how much is left. List what does not fit. Ask the user to confirm or
   change it. Do not write anything yet.
   Personal events are private: name them to the user while planning, but
   in the daily note write each only as "Personal (busy)" with its times,
   never its title or place.
6. When the user agrees: set scheduled=<day> on each chosen task, clear
   scheduled on carried-over tasks the user drops or set it to the day they
   choose, then write the plan section. Each line links its task or meeting
   note, for example "- 09:30-10:00 [[Meetings/2026/11/2026-11-19 Standup]]".
7. Finish with a two-line summary.

If a result says DRY RUN, nothing was written; tell the user, who can set
dry_run = false in the [obsidian] table of the config.
