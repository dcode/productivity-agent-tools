# Bitbucket

Bitbucket Data Center: reads of projects, repositories, pull requests, code,
builds and deployments, plus writes: a branch, pull-request comments (inline,
drafts, edits, tasks), reviews, and build statuses and Code Insights reports for
a CI run on your own machine. Writes are blocked while `dry_run` is on.

## Setup

```toml
[bitbucket]
path = "/bitbucket"         # or its own base_url if it is on a different host
default_project = "PROJ"    # optional: the project key you usually work in
```

Create an HTTP access token in Bitbucket (your profile, Manage account, HTTP
access tokens) with read permission, or write permission if you want the
writes, and store it with `set-token bitbucket`.

| Key | Default | Meaning |
|---|---|---|
| `path` | `/bitbucket` | Sub-path Bitbucket is served under |
| `default_max_results` | `25` | Rows returned when a call names no limit |
| `default_project` | none | Project key used when a call names none |
| `user_slug` | asked of Bitbucket | Your user slug, if Bitbucket cannot say |
| `ci` | `true` | Set `false` when no CI or CD server reports to this Bitbucket |

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `bitbucket_status` | read | Bitbucket version, the account, where the token came from, the default project |
| `bitbucket_search_code` | read | Search file contents across repositories, optionally within a project or repository |
| `bitbucket_list_projects` | read | Projects you can see, with their keys |
| `bitbucket_set_default_project` | session | Choose the project used when a call names none, until restart |
| `bitbucket_list_repositories` | read | Repositories in a project |
| `bitbucket_list_pull_requests` | read | Pull requests where you are reviewer, author or participant |
| `bitbucket_list_repository_pull_requests` | read | Every pull request in one repository, by state and text |
| `bitbucket_get_pull_request` | read | One pull request with description, reviewers, newest comments and build results |
| `bitbucket_get_pull_request_commits` | read | Commits in a pull request |
| `bitbucket_get_pull_request_changes` | read | Files a pull request changes |
| `bitbucket_get_pull_request_diff` | read | Unified diff, cut at a size limit |
| `bitbucket_get_pull_request_merge_status` | read | Whether a pull request can merge, and each check blocking it |
| `bitbucket_get_pull_request_activity` | read | History: pushes, comments, approvals, needs-work reviews, merges |
| `bitbucket_list_pull_request_tasks` | read | Open or resolved tasks on a pull request |
| `bitbucket_get_pull_request_issues` | read | Jira issues linked to a pull request, with summary, status and assignee when Jira is configured |
| `bitbucket_get_commit_builds` | read | CI build results for any commit, with totals and test counts |
| `bitbucket_get_code_insights` | read | Code Insights reports on a commit or pull request (pass/fail) and their findings by file and line, most severe first |
| `bitbucket_list_required_builds` | read | Builds that must pass before a repository's pull requests can merge |
| `bitbucket_get_deployment` | read | One deployment's state, by key, environment and run number |
| `bitbucket_get_file` | read | Lines of a file, numbered, at any branch, tag or commit |
| `bitbucket_create_pull_request` | write | Open a pull request from a pushed branch, titled after its Jira issue, with the default reviewers |
| `bitbucket_create_branch` | write | Create a feature, bugfix, hotfix, release or custom branch, named after a Jira issue |
| `bitbucket_add_pull_request_comment` | write | Comment on a pull request, a changed file or one line of its diff, reply to a comment, or add a task (Markdown) |
| `bitbucket_update_pull_request_comment` | write | Edit a comment's text, turn it into a task or back, or resolve or reopen it |
| `bitbucket_delete_pull_request_comment` | write (destructive) | Delete one of your comments or tasks |
| `bitbucket_get_pending_review` | read | Your draft comments on a pull request, not yet submitted |
| `bitbucket_submit_review` | write | Publish your draft comments at once, optionally approving or marking needs work, with a summary |
| `bitbucket_discard_review` | write (destructive) | Delete all your draft comments on a pull request |
| `bitbucket_review_pull_request` | write | Approve, mark as needing work, or withdraw your review |
| `bitbucket_report_build` | write | Report a build's result (state, tests, duration, link) on a commit or a pull request's latest commit |
| `bitbucket_report_code_insights` | write | Report a pass/fail report with findings shown on the lines of a pull request's diff |

## Notes

Most tools need a project key. Set `default_project` to the project you usually
work in and the agent can leave it out, or tell the agent which project to use:
it calls `bitbucket_set_default_project`, which lasts until the server restarts.

`bitbucket_create_branch` names a branch the way Bitbucket's own "Create branch"
dialog does: the branch type's prefix, the issue key, and the issue's summary in
lower case with dashes, such as `feature/ABC-123-retry-failed-uploads`. The
prefixes come from the repository's branching model, so a repository that uses
`feat/` or has switched a type off is respected; `custom` has no prefix. The
summary is looked up when Jira is configured. The branch starts from the model's
development branch (its production branch for a hotfix) unless you name a start
point. Because the name carries the issue key, the branch shows up on the issue
in Jira.

An inline comment names the file (`path`) and, for one line, `line`. Lines are
counted in the changed file (`side=new`, the default: added and unchanged lines)
or in the file before the change (`side=old`: removed lines), as the `+` and `-`
numbers of the diff's `@@` headers count them. The tool reads the pull request's
diff of that file to tell Bitbucket what kind of line it is, so the line must be
in the diff; if it is not, the error lists the lines that are. The result quotes
the line, in dry run too, so you and the agent can check it is the right one.
Leave out `line` to comment on the whole file. A task (`task=true`) can be
anchored the same way; a reply cannot, as it stays in its thread.

**Draft reviews.** With `pending=true` a comment is a draft: only you see it,
in the pull request's page, until `bitbucket_submit_review` publishes all your
drafts together (with an approval or needs-work and a summary comment, if you
like) or `bitbucket_discard_review` deletes them. This is the way to let an
agent review code for you: it drafts the comments, you read and edit them in the
browser, and you, or the agent when you say so, submit. Pass `reviewed_commit`
to submit and Bitbucket refuses the review if commits were pushed since.

Editing, resolving and deleting a comment read it first for its version, which
Bitbucket requires. Resolving a task marks it done; resolving a plain comment
resolves its thread. Bitbucket refuses to delete a comment that has replies.

`bitbucket_create_pull_request` follows the branching model the way
`bitbucket_create_branch` does: without a target, a hotfix branch goes to the
production branch and anything else to the development branch (else the
default branch). Bitbucket does not add a repository's default reviewers to a
pull request opened through its API, so the tool looks them up and adds them,
leaving you out. Without a title, a branch named after a Jira issue gives
"ABC-123 Summary".

A review is recorded as the token's owner, so the server needs your Bitbucket
user slug. It asks Bitbucket once per run (`bitbucket_status` shows the answer).
If `bitbucket_status` shows `user_slug: null`, set `user_slug` to the name in
your Bitbucket profile URL.

`bitbucket_search_code` uses the endpoint behind Bitbucket's own search page
(`rest/search/1.0/search`). Atlassian does not document it, so it may behave
differently between versions; if a server does not have it, the tool says so.
It accepts Bitbucket's
[search syntax](https://confluence.atlassian.com/bitbucketserver/search-for-code-in-bitbucket-server-814204781.html),
searches every project unless you name one, and only covers default branches.

If no CI or CD server reports builds or deployments to your Bitbucket, set
`ci = false`. The four build, report and deployment tools are then not offered, so the
agent does not try them, and reading a pull request skips the build lookup. The
two reporting tools stay on either way; once you report builds yourself (see
below), take `ci = false` out so the agent can read them.

Bitbucket has no way to list deployments. `bitbucket_get_deployment` needs the
deployment key, environment key and sequence number that your CI or CD server
reported, so the agent asks you for them rather than guessing.

Bitbucket text (comments) uses Markdown.

## Reporting builds from your own machine

Without a CI server, a script on your machine can run the checks and report
them, so the pull request shows a build result (and can require one before
merging) as it would with a CI server. The tools work from the command line
with `call`, using the same token and settings as the agent. `--no-dry-run` is
needed to send.

```bash
pat() {
  uv run --project ~/src/productivity-agent-tools productivity-agent-tools "$@"
}
pr=(repository=ansible-site project=OPS pull_request_id=42)

pat call bitbucket_report_build "${pr[@]}" state=inprogress \
  "name=pre-commit and pytest" --no-dry-run
# ... run `uv run pre-commit run --all-files` and `uv run pytest` in a clean checkout ...
pat call bitbucket_add_pull_request_comment "${pr[@]}" text="$(cat summary.md)" --no-dry-run
pat call bitbucket_report_build "${pr[@]}" state=failed tests_passed=40 tests_failed=2 \
  duration_seconds=95 "description=2 pre-commit hooks failed" \
  "url=https://bitbucket.example/...?commentId=76" --no-dry-run
```

- `pull_request_id` reports on the pull request's latest commit. Check that
  commit out (a `git worktree` keeps your working copy out of it) so the result
  is for the code it is shown on; or report on a commit with `commit_id` (the
  full hash).
- Keep `key` the same across runs (it defaults to `local-ci`): a status with the
  same key replaces the earlier one, so `inprogress` becomes the result.
- `url` is required by Bitbucket; it defaults to the pull request's page. The
  comment holding the results is a better target.
- `bitbucket_report_code_insights` adds a report whose findings appear on the
  changed lines of the diff, for linters: pass `annotations` as JSON, such as
  `annotations='[{"path": "roles/web/tasks/main.yml", "line": 12, "message":
  "Use FQCN", "severity": "medium"}]'`. A rerun replaces the report and its
  findings. A repository admin can make the build or the report a merge check.
