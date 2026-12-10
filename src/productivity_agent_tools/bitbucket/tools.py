"""MCP tool definitions for Bitbucket.

The tools annotated as writes change things in Bitbucket (branches, comments,
reviews), and dry-run blocks every one of them; the reads they make first, to
check and describe the change, still happen.
"""

from mcp.server.mcpserver import MCPServer

from productivity_agent_tools.bitbucket import reports
from productivity_agent_tools.bitbucket.branches import BranchType, issue_key_of
from productivity_agent_tools.bitbucket.client import (
    DEFAULT_DIFF_CHARS,
    DEFAULT_FILE_LINES,
    BitbucketClient,
    normalize_review,
)
from productivity_agent_tools.bitbucket.models import (
    BitbucketStatus,
    BranchWriteResult,
    BuildWriteResult,
    CodeInsights,
    CodeSearchResult,
    CommitBuilds,
    DefaultProject,
    Deployment,
    FileContent,
    InsightAnnotation,
    InsightData,
    InsightsWriteResult,
    MergeStatus,
    PendingReview,
    ProjectList,
    PullRequestActivity,
    PullRequestChanges,
    PullRequestCommits,
    PullRequestCreateResult,
    PullRequestDetail,
    PullRequestDiff,
    PullRequestIssues,
    PullRequestList,
    PullRequestTasks,
    PullRequestWriteResult,
    RepositoryList,
    RepositoryPullRequests,
    RequiredBuildList,
)
from productivity_agent_tools.capabilities import IssueTracker
from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.products import ToolContext
from productivity_agent_tools.repeats import RepeatGuard
from productivity_agent_tools.tooling import (
    DESTRUCTIVE_WRITE,
    IDEMPOTENT_WRITE,
    READ,
    SESSION_SETTING,
    WRITE,
    anticipated,
)
from productivity_agent_tools.writes import once, report

_REVIEW_WORDS: dict[str, str] = {
    "APPROVED": "approved",
    "NEEDS_WORK": "marked as needing work",
    "UNAPPROVED": "no longer approved or marked as needing work",
}


def register_bitbucket_tools(
    server: MCPServer,
    bitbucket: BitbucketClient,
    context: ToolContext,
    repeats: RepeatGuard[PullRequestWriteResult] | None = None,
) -> None:
    """Register every Bitbucket tool on an MCP server.

    Args:
        server: The MCP server to add tools to.
        bitbucket: Bitbucket client the tools call.
        context: Token source, extra cookie names, and the other products that are on;
            an ``IssueTracker`` among them adds issue details to linked issues.
        repeats: Guard against identical repeated writes; a default one is made when None.
    """
    guard = repeats if repeats is not None else RepeatGuard[PullRequestWriteResult]()
    branch_guard = RepeatGuard[BranchWriteResult]()
    build_guard = RepeatGuard[BuildWriteResult]()
    create_guard = RepeatGuard[PullRequestCreateResult]()
    insights_guard = RepeatGuard[InsightsWriteResult]()

    async def commit_target(
        project: str | None,
        repository: str,
        commit_id: str | None,
        pull_request_id: int | None,
    ) -> tuple[str, str, str, str | None, str]:
        """Resolve what a build or report is about: a commit, or a pull request's latest one.

        Args:
            project: Project key, or None for the default.
            repository: Repository slug.
            commit_id: A full commit hash, or None.
            pull_request_id: A pull request number, or None.

        Returns:
            Project key, repository slug, commit hash, the source branch's ref (for a
            pull request), and the page to link to.

        Raises:
            AgentToolsError: Unless exactly one of commit_id and pull_request_id is given.
        """
        if (commit_id is None) == (pull_request_id is None):
            raise AgentToolsError("Give either commit_id or pull_request_id (one of them).")
        if pull_request_id is not None:
            key, slug, number = bitbucket.pull_request_ref(project, repository, pull_request_id)
            commit, ref = await bitbucket.pull_request_head(slug, number, key)
            return key, slug, commit, ref, bitbucket.pull_request_url(key, slug, number)
        key, slug = bitbucket.repository_ref(project, repository)
        commit = reports.full_commit(commit_id or "")
        return key, slug, commit, None, bitbucket.commit_url(key, slug, commit)

    tracker = context.peer(IssueTracker)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_status() -> BitbucketStatus:
        """Check the Bitbucket connection: the account, where its token comes from, and dry-run.

        Call this first if another bitbucket_ tool fails, to see what is wrong. If
        the token is rejected or missing, only the user can fix that: ask them to
        run 'productivity-agent-tools set-token bitbucket'.
        """
        version = await bitbucket.server_version()
        await bitbucket.list_pull_requests(max_results=1)
        return BitbucketStatus(
            base_url=bitbucket.base_url,
            bitbucket_version=version,
            token_source=context.token_source,
            authenticated=True,
            user_slug=await bitbucket.user_slug(required=False),
            dry_run=bitbucket.dry_run,
            default_project=bitbucket.default_project,
            extra_cookies=list(context.cookie_names),
        )

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_search_code(
        query: str,
        project: str | None = None,
        repository: str | None = None,
        max_results: int | None = None,
    ) -> CodeSearchResult:
        """Search file contents across every repository the user can see.

        Use it to find where something is defined or used. The query is plain
        text and may include Bitbucket's modifiers, such as ext:py, lang:java
        or path:deploy. The search covers all projects unless project or
        repository is given; the default project is not applied. Only default
        branches are indexed.

        Args:
            query: What to search for.
            project: Only search this project key.
            repository: Only search this repository slug (give project too).
            max_results: Maximum files to return (default from config, at most 100).
        """
        return await bitbucket.search_code(query, project, repository, max_results)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_list_projects(
        name: str | None = None, max_results: int | None = None
    ) -> ProjectList:
        """List the Bitbucket projects the user can see, with their keys.

        Args:
            name: Only projects whose name contains this text.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await bitbucket.list_projects(name, max_results)

    @server.tool(annotations=SESSION_SETTING)
    @anticipated
    async def bitbucket_set_default_project(project: str) -> DefaultProject:
        """Choose the project other Bitbucket tools use when a call names no project.

        Use this when the user says which project they work in. It lasts until
        the server restarts and changes nothing in Bitbucket.

        Args:
            project: Project key, such as PROJ, from bitbucket_list_projects.
        """
        return await bitbucket.set_default_project(project)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_list_repositories(
        project: str | None = None, max_results: int | None = None
    ) -> RepositoryList:
        """List the repositories in a project, with their slugs.

        Args:
            project: Project key; leave out to use the default project.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await bitbucket.list_repositories(project, max_results)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_list_pull_requests(
        role: str = "reviewer", state: str = "open", max_results: int | None = None
    ) -> PullRequestList:
        """List pull requests across all repositories that involve the user, newest first.

        Use role "reviewer" for pull requests waiting on the user's review (a
        reviewer whose status is UNAPPROVED has not reviewed yet) and role
        "author" for the user's own pull requests. To see every pull request in
        a repository, use bitbucket_list_repository_pull_requests instead.

        Args:
            role: The user's role: reviewer, author or participant.
            state: open, merged, declined or all.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await bitbucket.list_pull_requests(role, state, max_results)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_list_repository_pull_requests(
        repository: str,
        project: str | None = None,
        state: str = "open",
        filter_text: str | None = None,
        max_results: int | None = None,
    ) -> RepositoryPullRequests:
        """List the pull requests in one repository, whoever is involved, newest first.

        Args:
            repository: Repository slug, such as my-service.
            project: Project key; leave out to use the default project.
            state: open, merged, declined or all.
            filter_text: Only pull requests whose title or description contains this text.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await bitbucket.list_repository_pull_requests(
            repository, project, state, filter_text, max_results
        )

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pull_request(
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_comments: int = 10,
    ) -> PullRequestDetail:
        """Get one pull request: description, reviewers, newest comments and build results.

        Text is in Markdown. For the code itself use
        bitbucket_get_pull_request_changes and bitbucket_get_pull_request_diff;
        for what blocks a merge use bitbucket_get_pull_request_merge_status.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
            max_comments: How many of the newest comments to include (0 for none).
        """
        return await bitbucket.get_pull_request(repository, pull_request_id, project, max_comments)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pull_request_commits(
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_results: int | None = None,
    ) -> PullRequestCommits:
        """List the commits in a pull request, newest first.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await bitbucket.get_pull_request_commits(
            repository, pull_request_id, project, max_results
        )

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pull_request_changes(
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_results: int | None = None,
    ) -> PullRequestChanges:
        """List the files a pull request adds, modifies, deletes or moves.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await bitbucket.get_pull_request_changes(
            repository, pull_request_id, project, max_results
        )

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pull_request_diff(
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        context_lines: int = 3,
        max_chars: int = DEFAULT_DIFF_CHARS,
    ) -> PullRequestDiff:
        """Get the unified diff of a pull request.

        Large diffs are cut at max_chars; the result says so and gives the full
        length. Check bitbucket_get_pull_request_changes first to see how big
        the change is.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
            context_lines: Unchanged lines to show around each change.
            max_chars: Longest diff to return (at most 100,000 characters).
        """
        return await bitbucket.get_pull_request_diff(
            repository, pull_request_id, project, context_lines, max_chars
        )

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pull_request_merge_status(
        repository: str, pull_request_id: int, project: str | None = None
    ) -> MergeStatus:
        """Check whether a pull request can be merged now and, if not, what blocks it.

        Lists each blocking merge check, such as missing approvals, failed or
        missing builds, open tasks or merge conflicts. Use it to tell the user
        what is left before a pull request can go in.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
        """
        return await bitbucket.get_merge_status(repository, pull_request_id, project)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pull_request_activity(
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_results: int | None = None,
    ) -> PullRequestActivity:
        """Get a pull request's history, newest first: pushes, comments, reviews and merges.

        Use it to see what changed since the user last looked, such as new
        commits (RESCOPED), approvals, needs-work reviews (REVIEWED) or new
        comments and replies.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
            max_results: Maximum events to return (default from config, at most 100).
        """
        return await bitbucket.get_pull_request_activity(
            repository, pull_request_id, project, max_results
        )

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_list_pull_request_tasks(
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        state: str = "open",
        max_results: int | None = None,
    ) -> PullRequestTasks:
        """List the tasks on a pull request, which must usually be resolved before merging.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
            state: open, resolved or all.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await bitbucket.list_pull_request_tasks(
            repository, pull_request_id, project, state, max_results
        )

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pull_request_issues(
        repository: str, pull_request_id: int, project: str | None = None
    ) -> PullRequestIssues:
        """List the Jira issue keys a pull request is linked to through its commits and title.

        When Jira is configured too, each issue's summary, status and assignee are
        included. The keys work with the jira_ tools, such as jira_get_issue.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
        """
        found = await bitbucket.get_pull_request_issues(repository, pull_request_id, project)
        if tracker is None or not found.issues:
            return found
        try:
            details = await tracker.describe_issues([issue.key for issue in found.issues])
        except AgentToolsError as exc:
            return found.model_copy(update={"details_note": f"Jira did not describe them: {exc}"})
        return found.model_copy(
            update={
                "issues": [
                    issue.model_copy(
                        update={
                            "summary": details[issue.key].summary,
                            "status": details[issue.key].status,
                            "assignee": details[issue.key].assignee,
                        }
                    )
                    if issue.key in details
                    else issue
                    for issue in found.issues
                ]
            }
        )

    if bitbucket.settings.ci:

        @server.tool(annotations=READ)
        @anticipated
        async def bitbucket_get_commit_builds(
            commit_id: str, max_results: int | None = None
        ) -> CommitBuilds:
            """Get every CI build result reported for a commit, with totals by state.

            For a pull request, bitbucket_get_pull_request already shows the builds
            of its latest commit; use this for any other commit, or for test counts
            and descriptions when there are many builds. Builds are stored per
            commit, so no project or repository is needed.

            Args:
                commit_id: Commit hash, full or abbreviated.
                max_results: Maximum builds to return (default from config, at most 100).
            """
            return await bitbucket.get_commit_builds(commit_id, max_results)

        @server.tool(annotations=READ)
        @anticipated
        async def bitbucket_get_code_insights(
            repository: str,
            commit_id: str | None = None,
            pull_request_id: int | None = None,
            key: str | None = None,
            max_findings: int = 100,
            project: str | None = None,
        ) -> CodeInsights:
            """Read the Code Insights reports on a commit (linters, scanners) and their findings.

            Each report has a pass/fail result; each finding has a file, line,
            severity and message, most severe first. Use it to see why a
            pull request's checks failed and which lines to fix. Give commit_id
            (the full hash) or pull_request_id (its latest commit).

            Args:
                repository: Repository slug, such as my-service.
                commit_id: Full commit hash.
                pull_request_id: Pull request whose latest commit to read, instead.
                key: Only this report, such as local-ci; leave out for all.
                max_findings: Most findings to return (default 100, at most 1000).
                project: Project key; leave out to use the default project.
            """
            project_key, slug, commit, _ref, _page = await commit_target(
                project, repository, commit_id, pull_request_id
            )
            wanted = reports.report_key(key) if key is not None and key.strip() else None
            return await bitbucket.get_code_insights(
                project_key, slug, commit, wanted, max_findings
            )

        @server.tool(annotations=READ)
        @anticipated
        async def bitbucket_list_required_builds(
            repository: str, project: str | None = None, max_results: int | None = None
        ) -> RequiredBuildList:
            """List which builds must pass before a pull request into a repository can merge.

            Args:
                repository: Repository slug, such as my-service.
                project: Project key; leave out to use the default project.
                max_results: Maximum rows to return (default from config, at most 100).
            """
            return await bitbucket.list_required_builds(repository, project, max_results)

        @server.tool(annotations=READ)
        @anticipated
        async def bitbucket_get_deployment(
            repository: str,
            commit_id: str,
            deployment_key: str,
            environment_key: str,
            sequence_number: int,
            project: str | None = None,
        ) -> Deployment:
            """Get the state of one deployment that a CI or CD server reported for a commit.

            Bitbucket cannot list deployments: all three identifiers (deployment
            key, environment key and sequence number) must come from the user or
            from the CI or CD server. Do not guess them.

            Args:
                repository: Repository slug, such as my-service.
                commit_id: Commit hash the deployment delivered.
                deployment_key: Deployment key, as the CI or CD server reported it.
                environment_key: Environment key, such as production.
                sequence_number: Run number of the deployment.
                project: Project key; leave out to use the default project.
            """
            return await bitbucket.get_deployment(
                repository, commit_id, deployment_key, environment_key, sequence_number, project
            )

    @server.tool(annotations=WRITE)
    @anticipated
    async def bitbucket_create_branch(
        repository: str,
        branch_type: BranchType = "feature",
        issue_key: str | None = None,
        name: str | None = None,
        project: str | None = None,
        start_point: str | None = None,
    ) -> BranchWriteResult:
        """Create a branch, named the way Bitbucket's branching model names it.

        Visible to everyone with access to the repository; confirm the name
        with the user first. Give an issue_key to start work on a Jira issue:
        the branch is then named <prefix><KEY>-<summary>, such as
        feature/ABC-123-retry-failed-uploads, and shows up on the issue in
        Jira. The summary is looked up when Jira is configured; without it the
        name is <prefix><KEY>. Give name to choose the words yourself.

        branch_type picks the prefix: feature, bugfix, hotfix or release use
        the repository's own prefixes (usually feature/, bugfix/, hotfix/,
        release/); custom has no prefix and uses name exactly as given. A
        release is usually named for its version, such as name="1.4.0".

        In dry-run mode nothing is created and the result shows the name and
        the request that would have been made; the name is still checked, and
        a branch that already exists is refused. An identical request within
        30 seconds is not sent again.

        Args:
            repository: Repository slug, such as my-service.
            branch_type: feature (default), bugfix, hotfix, release or custom.
            issue_key: Jira issue key to name the branch after, such as ABC-123.
            name: Words after the prefix (spaces become dashes); for custom, the whole
                branch name. Leave out to use the issue's summary.
            project: Project key; leave out to use the default project.
            start_point: Branch, tag or commit to start from. Leave out for the
                repository's development branch (its production branch for a hotfix).
        """
        key, slug = bitbucket.repository_ref(project, repository)
        issue = issue_key_of(issue_key) if issue_key and issue_key.strip() else None
        summary: str | None = None
        lookup_note: str | None = None
        if issue and tracker is not None and not (name and name.strip()):
            try:
                found = await tracker.describe_issues([issue])
            except AgentToolsError as exc:
                lookup_note = f"Jira did not give the issue's summary, so it was left out: {exc}"
            else:
                if issue not in found:
                    raise AgentToolsError(
                        f"Jira has no issue {issue} that you can see, so no branch was created. "
                        "Check the key, or give name to create the branch anyway."
                    )
                summary = found[issue].summary

        async def send() -> BranchWriteResult:
            branch, start, note, outcome = await bitbucket.create_branch(
                slug,
                branch_type,
                project=key,
                issue_key=issue,
                name=name,
                summary=summary,
                start_point=start_point,
            )
            notes = " ".join(n for n in (note, lookup_note) if n)
            return BranchWriteResult.model_validate(
                {
                    **report(
                        "create_branch",
                        "Bitbucket",
                        outcome,
                        f"Created branch {branch} in {key}/{slug} from {start}.",
                    ),
                    "project": key,
                    "repository": slug,
                    "branch": branch,
                    "branch_type": branch_type.strip().casefold(),
                    "start_point": start,
                    "issue_key": issue,
                    "note": notes or None,
                    "url": bitbucket.branch_url(key, slug, branch) if outcome.sent else None,
                }
            )

        signature = ("create_branch", key, slug, branch_type, issue, name, summary, start_point)
        return await once(branch_guard, signature, send)

    @server.tool(annotations=WRITE)
    @anticipated
    async def bitbucket_add_pull_request_comment(
        repository: str,
        pull_request_id: int,
        text: str,
        project: str | None = None,
        reply_to: int | None = None,
        task: bool = False,
        path: str | None = None,
        line: int | None = None,
        side: str = "new",
        pending: bool = False,
    ) -> PullRequestWriteResult:
        """Comment on a pull request, a file or one line of its diff, or reply. Visible to the team.

        Write the text in Markdown. The comment is attributed to the user. To
        reply, pass the id of the comment from bitbucket_get_pull_request or
        bitbucket_get_pull_request_activity; a reply stays in its thread, so
        leave out path and line. With task=true the comment becomes a task
        that must be resolved before merging.

        For an inline comment pass path (a file the pull request changes,
        as bitbucket_get_pull_request_changes lists it) and line. line counts
        lines in the changed file (side=new, for added and unchanged lines,
        the "+" numbers of the diff's @@ headers) or in the file before the
        change (side=old, for removed lines, the "-" numbers). The line must be
        in the diff; if it is not, the error lists the lines that are. Leave
        out line to comment on the whole file. The result's message quotes the
        line, so check it is the one you meant. On a line comment, a fenced
        ```suggestion block proposes replacement lines the author can apply.

        With pending=true the comment is a draft of the user's review: only
        the user sees it until bitbucket_submit_review publishes all drafts
        at once (or bitbucket_discard_review deletes them). Prefer drafts when
        reviewing code for the user, so they can read and edit them first.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made. Call this once per comment: an identical comment
        on the same place within 30 seconds is not sent again.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            text: Comment text in Markdown.
            project: Project key; leave out to use the default project.
            reply_to: Id of the comment to reply to; leave out for a new comment.
            task: True to add a task (blocker comment) instead of a plain comment.
            path: File to comment on, such as src/app.py; leave out for the pull request.
            line: Line of that file to comment on; leave out for the whole file.
            side: new (default) to count lines in the changed file, old in the old file.
            pending: True to add a draft, seen only by the user until the review is submitted.
        """
        key, slug, number = bitbucket.pull_request_ref(project, repository, pull_request_id)
        if line is not None and path is None:
            raise AgentToolsError("Give the file's path with line.")
        if path is not None and reply_to is not None:
            raise AgentToolsError(
                "A reply goes in its comment's thread, wherever that is. Leave out path and "
                "line, or leave out reply_to."
            )

        async def send() -> PullRequestWriteResult:
            anchor = (
                await bitbucket.comment_anchor(slug, number, path, line, side, key)
                if path is not None
                else None
            )
            outcome = await bitbucket.add_comment(
                slug, number, text, key, reply_to, task, anchor, pending
            )
            kind = "Task" if task else "Reply" if reply_to is not None else "Comment"
            if pending:
                kind = f"Draft {kind.lower()}"
            target = f"{key}/{slug} pull request {number}"
            done = (
                f"{kind} added on {anchor.where} in {target}."
                if anchor is not None
                else f"{kind} added to {target}."
            )
            if pending:
                done += " Only the user sees it until the review is submitted."
            fields = report("add_task" if task else "add_comment", "Bitbucket", outcome, done)
            if anchor is not None and not outcome.sent:
                fields["message"] = f"{fields['message']} It would go on {anchor.where}."
            new_id = outcome.response.get("id") if isinstance(outcome.response, dict) else None
            comment_id = new_id if isinstance(new_id, int) else None
            page = bitbucket.pull_request_url(key, slug, number)
            return PullRequestWriteResult.model_validate(
                {
                    **fields,
                    "project": key,
                    "repository": slug,
                    "pull_request_id": number,
                    "comment_id": comment_id,
                    "url": f"{page}?commentId={comment_id}" if comment_id is not None else page,
                }
            )

        signature = (
            "add_comment",
            key,
            slug,
            number,
            reply_to,
            task,
            path,
            line,
            side,
            pending,
            text,
        )
        return await once(guard, signature, send)

    @server.tool(annotations=IDEMPOTENT_WRITE)
    @anticipated
    async def bitbucket_review_pull_request(
        repository: str,
        pull_request_id: int,
        review: str,
        project: str | None = None,
    ) -> PullRequestWriteResult:
        """Approve a pull request, mark it as needing work, or withdraw either. Visible to the team.

        The review is recorded as the user's. Bitbucket refuses a review of the
        user's own pull request. To explain a needs-work review, add a comment
        with bitbucket_add_pull_request_comment as well.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made. An identical review of the same pull request
        within 30 seconds is not sent again.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            review: approve, needs_work, or unapprove (clears an approval or needs-work).
            project: Project key; leave out to use the default project.
        """
        key, slug, number = bitbucket.pull_request_ref(project, repository, pull_request_id)

        async def send() -> PullRequestWriteResult:
            status, outcome = await bitbucket.set_review(slug, number, review, key)
            return PullRequestWriteResult.model_validate(
                {
                    **report(
                        f"review_{status.lower()}",
                        "Bitbucket",
                        outcome,
                        f"{key}/{slug} pull request {number} is now {_REVIEW_WORDS[status]} "
                        "by the user.",
                    ),
                    "project": key,
                    "repository": slug,
                    "pull_request_id": number,
                    "url": bitbucket.pull_request_url(key, slug, number),
                }
            )

        return await once(guard, ("review", key, slug, number, normalize_review(review)), send)

    @server.tool(annotations=IDEMPOTENT_WRITE)
    @anticipated
    async def bitbucket_update_pull_request_comment(
        repository: str,
        pull_request_id: int,
        comment_id: int,
        text: str | None = None,
        task: bool | None = None,
        resolved: bool | None = None,
        project: str | None = None,
    ) -> PullRequestWriteResult:
        """Edit a pull-request comment, make it a task or not, or resolve or reopen it.

        Visible to the team. Give any of text, task and resolved; what is left
        out stays as it is.
        Only the comment's author may change its text. resolved=true resolves
        a task, or the thread of a plain comment; resolved=false reopens it.
        Comment ids are in bitbucket_get_pull_request,
        bitbucket_get_pull_request_activity and bitbucket_list_pull_request_tasks.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            comment_id: Id of the comment or task.
            text: New comment text in Markdown; leave out to keep it.
            task: true to make it a task, false a plain comment; leave out to keep it.
            resolved: true to resolve, false to reopen; leave out to leave it.
            project: Project key; leave out to use the default project.
        """
        key, slug, number = bitbucket.pull_request_ref(project, repository, pull_request_id)

        async def send() -> PullRequestWriteResult:
            changes, outcome = await bitbucket.update_comment(
                slug, number, comment_id, key, text, task, resolved
            )
            page = bitbucket.pull_request_url(key, slug, number)
            return PullRequestWriteResult.model_validate(
                {
                    **report(
                        "update_comment",
                        "Bitbucket",
                        outcome,
                        f"Comment {comment_id} on {key}/{slug} pull request {number}: "
                        f"{', '.join(changes)}.",
                    ),
                    "project": key,
                    "repository": slug,
                    "pull_request_id": number,
                    "comment_id": comment_id,
                    "url": f"{page}?commentId={comment_id}",
                }
            )

        signature = ("update_comment", key, slug, number, comment_id, text, task, resolved)
        return await once(guard, signature, send)

    @server.tool(annotations=DESTRUCTIVE_WRITE)
    @anticipated
    async def bitbucket_delete_pull_request_comment(
        repository: str,
        pull_request_id: int,
        comment_id: int,
        project: str | None = None,
    ) -> PullRequestWriteResult:
        """Delete one of the user's pull-request comments or tasks. Cannot be undone.

        Bitbucket refuses a comment that has replies, and someone else's
        comment unless the user administers the repository. Delete only what
        the user asked to delete.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            comment_id: Id of the comment or task.
            project: Project key; leave out to use the default project.
        """
        key, slug, number = bitbucket.pull_request_ref(project, repository, pull_request_id)

        async def send() -> PullRequestWriteResult:
            excerpt, outcome = await bitbucket.delete_comment(slug, number, comment_id, key)
            return PullRequestWriteResult.model_validate(
                {
                    **report(
                        "delete_comment",
                        "Bitbucket",
                        outcome,
                        f'Comment {comment_id} ("{excerpt}") deleted from {key}/{slug} '
                        f"pull request {number}.",
                    ),
                    "project": key,
                    "repository": slug,
                    "pull_request_id": number,
                    "comment_id": comment_id,
                    "url": bitbucket.pull_request_url(key, slug, number),
                }
            )

        return await once(guard, ("delete_comment", key, slug, number, comment_id), send)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_pending_review(
        repository: str, pull_request_id: int, project: str | None = None
    ) -> PendingReview:
        """List the user's draft comments on a pull request: their review, not yet submitted.

        Drafts are added with bitbucket_add_pull_request_comment and
        pending=true, and only the user sees them until bitbucket_submit_review.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
        """
        return await bitbucket.pending_review(repository, pull_request_id, project)

    @server.tool(annotations=WRITE)
    @anticipated
    async def bitbucket_submit_review(
        repository: str,
        pull_request_id: int,
        review: str = "comment",
        text: str | None = None,
        reviewed_commit: str | None = None,
        project: str | None = None,
    ) -> PullRequestWriteResult:
        """Publish all of the user's draft comments on a pull request at once. Visible to the team.

        Optionally approve or mark as needing work in the same step, and add a
        general comment summing up. Pass reviewed_commit (the latest_commit
        from bitbucket_get_pull_request when you reviewed) so Bitbucket refuses
        the review if new commits arrived since. Only submit when the user
        asked to; otherwise leave the drafts for them to read.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            review: comment (default: no verdict), approve, or needs_work.
            text: A general comment in Markdown to publish with the review.
            reviewed_commit: Commit hash the review was made on.
            project: Project key; leave out to use the default project.
        """
        key, slug, number = bitbucket.pull_request_ref(project, repository, pull_request_id)

        async def send() -> PullRequestWriteResult:
            drafts, outcome = await bitbucket.submit_review(
                slug, number, key, review, text, reviewed_commit
            )
            verdict = outcome.payload.get("participantStatus")
            said = (
                f", and the pull request is now {_REVIEW_WORDS[verdict]} by the user"
                if (isinstance(verdict, str))
                else ""
            )
            return PullRequestWriteResult.model_validate(
                {
                    **report(
                        "submit_review",
                        "Bitbucket",
                        outcome,
                        f"Review submitted on {key}/{slug} pull request {number}: {drafts} "
                        f"draft comment{'' if drafts == 1 else 's'} published{said}.",
                    ),
                    "project": key,
                    "repository": slug,
                    "pull_request_id": number,
                    "draft_comments": drafts,
                    "url": bitbucket.pull_request_url(key, slug, number),
                }
            )

        signature = ("submit_review", key, slug, number, review, text, reviewed_commit)
        return await once(guard, signature, send)

    @server.tool(annotations=DESTRUCTIVE_WRITE)
    @anticipated
    async def bitbucket_discard_review(
        repository: str, pull_request_id: int, project: str | None = None
    ) -> PullRequestWriteResult:
        """Delete all of the user's draft comments on a pull request. Cannot be undone.

        Only drafts (pending comments) go; published comments stay. Discard
        only when the user asked to.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made.

        Args:
            repository: Repository slug, such as my-service.
            pull_request_id: Pull request number within the repository.
            project: Project key; leave out to use the default project.
        """
        key, slug, number = bitbucket.pull_request_ref(project, repository, pull_request_id)

        async def send() -> PullRequestWriteResult:
            drafts, outcome = await bitbucket.discard_review(slug, number, key)
            return PullRequestWriteResult.model_validate(
                {
                    **report(
                        "discard_review",
                        "Bitbucket",
                        outcome,
                        f"Review discarded on {key}/{slug} pull request {number}: {drafts} "
                        f"draft comment{'' if drafts == 1 else 's'} deleted.",
                    ),
                    "project": key,
                    "repository": slug,
                    "pull_request_id": number,
                    "draft_comments": drafts,
                    "url": bitbucket.pull_request_url(key, slug, number),
                }
            )

        return await once(guard, ("discard_review", key, slug, number), send)

    @server.tool(annotations=IDEMPOTENT_WRITE)
    @anticipated
    async def bitbucket_report_build(
        repository: str,
        state: str,
        commit_id: str | None = None,
        pull_request_id: int | None = None,
        key: str = "local-ci",
        name: str | None = None,
        url: str | None = None,
        description: str | None = None,
        duration_seconds: float | None = None,
        build_number: str | None = None,
        ref: str | None = None,
        tests_passed: int | None = None,
        tests_failed: int | None = None,
        tests_skipped: int | None = None,
        project: str | None = None,
    ) -> BuildWriteResult:
        """Report a build's result on a commit, as a CI server would. Visible to the team.

        The status shows on the commit and on every pull request whose latest
        commit it is, and counts toward required builds. Give commit_id (the
        full 40-character hash) or pull_request_id (its latest commit is
        used, with its branch as ref). Report state=inprogress when a run
        starts, then the result with the same key: a status with the same key
        replaces the earlier one. url should point at the results, such as the
        pull-request comment that holds them; it defaults to the pull request
        or commit page.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made.

        Args:
            repository: Repository slug, such as my-service.
            state: successful, failed, inprogress, cancelled or unknown.
            commit_id: Full hash of the commit that was built.
            pull_request_id: Pull request whose latest commit was built, instead of commit_id.
            key: The build's key (default local-ci); keep it the same across runs.
            name: Name shown for the build, such as "pre-commit and pytest".
            url: Web address of the results.
            description: One line about the run, such as "2 hooks failed".
            duration_seconds: How long the run took.
            build_number: The run's number.
            ref: Branch it ran on (refs/heads/... or a branch name).
            tests_passed: Tests that passed.
            tests_failed: Tests that failed.
            tests_skipped: Tests that were skipped.
            project: Project key; leave out to use the default project.
        """
        bitbucket_state = reports.build_state(state)
        project_key, slug, commit, head_ref, page = await commit_target(
            project, repository, commit_id, pull_request_id
        )
        build_url = url.strip() if url is not None and url.strip() else page
        payload = reports.build_payload(
            key=key,
            state=bitbucket_state,
            url=build_url,
            name=name,
            description=description,
            duration_seconds=duration_seconds,
            build_number=build_number,
            ref=reports.build_ref(ref) or head_ref,
            tests=(tests_passed, tests_failed, tests_skipped),
        )

        async def send() -> BuildWriteResult:
            outcome = await bitbucket.report_build(project_key, slug, commit, payload)
            counts = [
                f"{count} {word}"
                for count, word in (
                    (tests_passed, "passed"),
                    (tests_failed, "failed"),
                    (tests_skipped, "skipped"),
                )
                if count is not None
            ]
            tests = f" (tests: {', '.join(counts)})" if counts else ""
            return BuildWriteResult.model_validate(
                {
                    **report(
                        "report_build",
                        "Bitbucket",
                        outcome,
                        f"Build {payload['key']} reported as {bitbucket_state} on "
                        f"{project_key}/{slug} commit {commit[:12]}{tests}.",
                    ),
                    "project": project_key,
                    "repository": slug,
                    "commit": commit,
                    "key": payload["key"],
                    "state": bitbucket_state,
                    "build_url": payload["url"],
                }
            )

        signature = ("report_build", project_key, slug, commit, repr(sorted(payload.items())))
        return await once(build_guard, signature, send)

    @server.tool(annotations=IDEMPOTENT_WRITE)
    @anticipated
    async def bitbucket_report_code_insights(
        repository: str,
        title: str,
        commit_id: str | None = None,
        pull_request_id: int | None = None,
        key: str = "local-ci",
        result: str | None = None,
        details: str | None = None,
        reporter: str | None = None,
        link: str | None = None,
        data: list[InsightData] | None = None,
        annotations: list[InsightAnnotation] | None = None,
        project: str | None = None,
    ) -> InsightsWriteResult:
        """Report a Code Insights report on a commit: a pass/fail summary and findings on lines.

        Visible to the team. For linters and checks: each annotation (file,
        line, message, severity) shows on its line in a pull request's diff,
        but only on lines the pull request changes; one without a path shows
        in the report's overview. The report shows on the pull requests whose
        latest commit it is, and can be made a required check. Give commit_id
        (the full hash) or pull_request_id (its latest commit). A report with
        the same key replaces the earlier one and its annotations, so re-runs
        do not pile up. Up to six data fields (such as counts) show on the
        report; at most 1,000 annotations are kept, most severe first.

        In dry-run mode nothing is sent and the result shows the report's
        request; the delete before it and the annotations after it are counted
        in the message.

        Args:
            repository: Repository slug, such as my-service.
            title: Report name, such as "pre-commit".
            commit_id: Full hash of the commit that was checked.
            pull_request_id: Pull request whose latest commit was checked, instead.
            key: The report's key (default local-ci); keep it the same across runs.
            result: pass or fail; leave out for a report without a verdict.
            details: What was checked, a few lines at most.
            reporter: The tool that made it, such as "local-ci".
            link: Web address of the full results.
            data: Up to six labelled values, such as {"title": "Findings", "value": 3}.
            annotations: Findings: message, severity (high/medium/low), path, line, type, link.
            project: Project key; leave out to use the default project.
        """
        report_key = reports.report_key(key)
        body = reports.report_payload(
            title=title,
            result=reports.insight_result(result),
            details=details,
            reporter=reporter,
            link=link,
            data=data or [],
        )
        notes, left_out = reports.annotations_payload(annotations or [])
        project_key, slug, commit, _ref, _page = await commit_target(
            project, repository, commit_id, pull_request_id
        )

        async def send() -> InsightsWriteResult:
            outcome, _added = await bitbucket.report_insights(
                project_key, slug, commit, report_key, body, notes
            )
            verdict = body.get("result")
            said = f" ({verdict})" if isinstance(verdict, str) else ""
            dropped = f", {left_out} left out over the cap of 1,000" if left_out else ""
            fields = report(
                "report_code_insights",
                "Bitbucket",
                outcome,
                f"Report {report_key}{said} replaced on {project_key}/{slug} commit "
                f"{commit[:12]} with {len(notes)} annotation{'' if len(notes) == 1 else 's'}"
                f"{dropped}.",
            )
            if not outcome.sent:
                fields["message"] = (
                    f"{fields['message']} The report with this key would be deleted first, and "
                    f"{len(notes)} annotation{'' if len(notes) == 1 else 's'} added after it"
                    f"{dropped}."
                )
            return InsightsWriteResult.model_validate(
                {
                    **fields,
                    "project": project_key,
                    "repository": slug,
                    "commit": commit,
                    "key": report_key,
                    "result": verdict if isinstance(verdict, str) else None,
                    "annotations": len(notes),
                    "annotations_left_out": left_out,
                }
            )

        signature = (
            "report_insights",
            project_key,
            slug,
            commit,
            report_key,
            repr(body),
            repr(notes),
        )
        return await once(insights_guard, signature, send)

    @server.tool(annotations=READ)
    @anticipated
    async def bitbucket_get_file(
        repository: str,
        path: str,
        at: str | None = None,
        start_line: int = 1,
        max_lines: int = DEFAULT_FILE_LINES,
        project: str | None = None,
    ) -> FileContent:
        """Read lines of a file in a repository, numbered, at a branch, tag or commit.

        Use it to see more of a file than a diff shows, for example while
        reviewing a pull request (pass at= its latest_commit) or to find the
        line number for an inline comment. Long files come in parts: read on
        from last_line + 1 while more_available is true.

        Args:
            repository: Repository slug, such as my-service.
            path: File path from the repository's root, such as roles/web/tasks/main.yml.
            at: Branch, tag or commit hash; leave out for the default branch.
            start_line: First line to return (default 1).
            max_lines: How many lines (default 200, at most 1000).
            project: Project key; leave out to use the default project.
        """
        return await bitbucket.get_file(repository, path, project, at, start_line, max_lines)

    @server.tool(annotations=WRITE)
    @anticipated
    async def bitbucket_create_pull_request(
        repository: str,
        source_branch: str,
        target_branch: str | None = None,
        title: str | None = None,
        description: str | None = None,
        reviewers: list[str] | None = None,
        add_default_reviewers: bool = True,
        draft: bool = False,
        project: str | None = None,
    ) -> PullRequestCreateResult:
        """Open a pull request from a pushed branch. Visible to the team; reviewers are notified.

        Confirm the branches and title with the user first. The source branch
        must already be pushed. Leave out target_branch to use the
        repository's development branch (its production branch for a hotfix
        branch), else its default branch. Leave out title to name it after
        the Jira issue in the branch name ("ABC-123 Summary", the summary from
        Jira when it is configured) or else after the branch. The repository's
        default reviewers are added unless add_default_reviewers is false;
        reviewers adds more, by user name. draft=true opens a draft (Bitbucket
        8.18 and later).

        In dry-run mode nothing is created and the result shows the request
        that would have been made; the branches and reviewers are still looked up.

        Args:
            repository: Repository slug, such as my-service.
            source_branch: Branch with the changes, such as feature/ABC-123-retry.
            target_branch: Branch to merge into; leave out to choose as above.
            title: Title; leave out to derive it from the branch.
            description: Description in Markdown.
            reviewers: More reviewers, by Bitbucket user name.
            add_default_reviewers: Add the repository's default reviewers (default true).
            draft: Open as a draft.
            project: Project key; leave out to use the default project.
        """
        key, slug = bitbucket.repository_ref(project, repository)
        chosen = title.strip() if title is not None and title.strip() else None
        lookup_note: str | None = None
        if chosen is None:
            issue = bitbucket.branch_issue(source_branch)
            if issue and tracker is not None:
                try:
                    found = await tracker.describe_issues([issue])
                except AgentToolsError as exc:
                    lookup_note = f"Jira did not give the issue's summary: {exc}"
                else:
                    if issue in found:
                        chosen = f"{issue} {found[issue].summary}"
            chosen = chosen or bitbucket.branch_title(source_branch)
        names = tuple(reviewers or ())

        async def send() -> PullRequestCreateResult:
            target, asked, note, outcome = await bitbucket.create_pull_request(
                slug,
                source_branch,
                chosen,
                project=key,
                target_branch=target_branch,
                description=description,
                reviewers=names,
                default_reviewers=add_default_reviewers,
                draft=draft,
            )
            created = outcome.response.get("id") if isinstance(outcome.response, dict) else None
            number = created if isinstance(created, int) else None
            source = source_branch.strip().removeprefix("refs/heads/")
            who = f", reviewers: {', '.join(asked)}" if asked else ", no reviewers"
            done = (
                f"Opened {'draft ' if draft else ''}pull request {number} in {key}/{slug}: "
                f'"{chosen}", {source} into {target}{who}.'
            )
            notes = " ".join(n for n in (note, lookup_note) if n)
            return PullRequestCreateResult.model_validate(
                {
                    **report("create_pull_request", "Bitbucket", outcome, done),
                    "project": key,
                    "repository": slug,
                    "pull_request_id": number,
                    "title": chosen,
                    "source_branch": source,
                    "target_branch": target,
                    "reviewers": asked,
                    "note": notes or None,
                    "url": bitbucket.pull_request_url(key, slug, number) if number else None,
                }
            )

        signature = (
            "create_pull_request",
            key,
            slug,
            source_branch,
            target_branch,
            chosen,
            description,
            names,
            add_default_reviewers,
            draft,
        )
        return await once(create_guard, signature, send)
