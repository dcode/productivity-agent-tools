"""Bitbucket Data Center REST client (API 1.0) built on an ``ApiClient`` adapter."""

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from urllib.parse import quote

from pydantic import JsonValue

from productivity_agent_tools.api import ApiClient, WriteOutcome
from productivity_agent_tools.bitbucket.branches import (
    DEFAULT_PREFIXES,
    branch_name,
    check_ref_name,
)
from productivity_agent_tools.bitbucket.models import (
    Activity,
    BuildCounts,
    BuildStatus,
    ChangedFile,
    CodeHit,
    CodeInsights,
    CodeLine,
    CodeSearchResult,
    Commit,
    CommitBuilds,
    DefaultProject,
    Deployment,
    DeploymentEnvironment,
    FileContent,
    InsightFinding,
    InsightReport,
    InsightReportField,
    IssueCommit,
    LinkedIssue,
    MergeStatus,
    MergeVeto,
    PendingComment,
    PendingReview,
    Project,
    ProjectList,
    PullRequestActivity,
    PullRequestChanges,
    PullRequestComment,
    PullRequestCommits,
    PullRequestDetail,
    PullRequestDiff,
    PullRequestIssues,
    PullRequestList,
    PullRequestSummary,
    PullRequestTask,
    PullRequestTasks,
    Repository,
    RepositoryList,
    RepositoryPullRequests,
    RequiredBuild,
    RequiredBuildList,
    Reviewer,
    TestResults,
)
from productivity_agent_tools.bitbucket.settings import BitbucketSettings
from productivity_agent_tools.capabilities import SourcedTask
from productivity_agent_tools.errors import AgentToolsError, ApiError, NotFoundError
from productivity_agent_tools.payload import JsonObject, as_object, number, objects, text, value

ROLES: tuple[str, ...] = ("reviewer", "author", "participant")
STATES: tuple[str, ...] = ("open", "merged", "declined", "all")
TASK_STATES: tuple[str, ...] = ("open", "resolved", "all")
REVIEWS: dict[str, str] = {
    "approve": "APPROVED",
    "needs_work": "NEEDS_WORK",
    "unapprove": "UNAPPROVED",
}
REVIEW_SUBMISSIONS: tuple[str, ...] = ("comment", "approve", "needs_work")
SIDES: tuple[str, ...] = ("new", "old")
MAX_RESULTS_LIMIT: int = 100
_CHANGES_PAGES: int = 10
"""Pages of changed files searched for a comment's file: up to 1,000 files."""
_LISTED_FILES: int = 20
"""Changed files named when a comment's file is not among them."""
_SIDE: dict[str, tuple[str, str, str, str]] = {
    "new": ("TO", "destination", "ADDED", "destinationLine"),
    "old": ("FROM", "source", "REMOVED", "sourceLine"),
}
"""Per side of the diff: the anchor's fileType, the diff line's number key, the
segment type a change has on that side, and the hunk's first-line key."""
DEFAULT_DIFF_CHARS: int = 20_000
MAX_DIFF_CHARS: int = 100_000
_ACTIVITY_PAGE: int = 100
MAX_LINES_PER_HIT: int = 12
_HIGHLIGHT = re.compile(r"</?em>")
_NAME = re.compile(r"^~?[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
_COMMIT = re.compile(r"^[0-9a-fA-F]{4,64}$")
_ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
_TASK_KEY = re.compile(r"^(?P<project>[^/#\s]+)/(?P<repository>[^/#\s]+)#(?P<id>[1-9][0-9]*)$")
"""A pull request's key in the vault: ``PROJECT/repository#42``."""
_REVIEWED: frozenset[str] = frozenset({"APPROVED", "NEEDS_WORK"})
_BRANCH_ISSUE = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9_]*-[1-9][0-9]*)(?![0-9])")
MAX_FILE_LINES: int = 1000
DEFAULT_FILE_LINES: int = 200
# A deployment's lastUpdated is documented with a seconds-sized example, unlike
# every other Bitbucket timestamp; values below this are read as seconds.
_SECONDS_CUTOFF: int = 100_000_000_000


def _choice(value: str, allowed: tuple[str, ...], what: str) -> str:
    """Validate a value against a fixed set of choices.

    Args:
        value: What the caller gave, in any letter case.
        allowed: The accepted lower-case values.
        what: Name of the parameter, for the error message.

    Returns:
        The lower-cased value.

    Raises:
        AgentToolsError: If the value is not one of the choices.
    """
    cleaned = value.strip().lower()
    if cleaned not in allowed:
        raise AgentToolsError(f"'{value}' is not a valid {what}. Use one of: {', '.join(allowed)}.")
    return cleaned


@dataclass(frozen=True, slots=True)
class CommentAnchor:
    """Where in a pull request's diff a comment goes."""

    body: dict[str, JsonValue]
    """The anchor as Bitbucket's comment request takes it."""
    where: str
    """The place in words, for the tool's message."""


def _ranges(hunks: Sequence[JsonObject], first_key: str) -> list[tuple[int, int]]:
    """List the line ranges a diff's hunks show on one side.

    Args:
        hunks: The diff's hunks.
        first_key: ``sourceLine`` or ``destinationLine``.

    Returns:
        First and last line of each hunk that has lines on that side.
    """
    span_key = first_key.replace("Line", "Span")
    ranges: list[tuple[int, int]] = []
    for hunk in hunks:
        first, span = number(hunk, first_key), number(hunk, span_key)
        if first is not None and span:
            ranges.append((first, first + span - 1))
    return ranges


def _anchor_path(anchor: JsonValue) -> str | None:
    """Read a comment anchor's file path, which Bitbucket gives as text or as parts.

    Args:
        anchor: The comment's ``anchor`` object.

    Returns:
        The path, or None when the comment is not on a file.
    """
    path = value(anchor, "path")
    if isinstance(path, str):
        return path or None
    joined = text(path, "toString")
    if joined:
        return joined
    parts = value(path, "components")
    if isinstance(parts, list) and parts and all(isinstance(p, str) for p in parts):
        return "/".join(str(p) for p in parts)
    return None


def _is_pending(comment: JsonObject) -> bool:
    """Tell whether a comment is a draft of the user's unsubmitted review.

    Args:
        comment: A comment object.

    Returns:
        True for a pending comment.
    """
    return comment.get("pending") is True or text(comment, "state") == "PENDING"


def _pending(
    comment: JsonObject, parent: int | None, found: list[PendingComment], file: str | None
) -> None:
    """Collect the draft comments in one comment thread, depth first.

    Args:
        comment: A comment, with its replies under ``comments``.
        parent: Identifier of the comment it replies to, or None for a thread's root.
        found: Where the drafts go.
        file: The thread's file, which replies inherit.
    """
    file = _anchor_path(comment.get("anchor")) or file
    own_id = number(comment, "id")
    if _is_pending(comment):
        found.append(
            PendingComment(
                id=own_id,
                text=text(comment, "text") or "",
                task=text(comment, "severity") == "BLOCKER",
                reply_to=parent,
                file=file,
                line=number(comment, "anchor", "line") if parent is None else None,
            )
        )
    for reply in objects(comment.get("comments")):
        _pending(reply, own_id, found, file)


def normalize_review(review: str) -> str:
    """Turn a review choice into one of the keys of ``REVIEWS``.

    Args:
        review: The caller's choice, such as "Needs work" or "approve".

    Returns:
        The validated key, such as ``needs_work``.

    Raises:
        AgentToolsError: If it is not a known review.
    """
    return _choice(re.sub(r"[\s-]+", "_", review.strip()), tuple(REVIEWS), "review")


def _name(value: str, what: str) -> str:
    """Validate a project key or repository slug before it goes into a URL.

    Args:
        value: The key or slug as given by the caller.
        what: Name of the parameter, for the error message.

    Returns:
        The value with surrounding whitespace removed.

    Raises:
        AgentToolsError: If the value has characters a key or slug cannot.
    """
    cleaned = value.strip()
    if not _NAME.fullmatch(cleaned):
        raise AgentToolsError(f"'{value}' is not a valid {what}.")
    return cleaned


def _commit(value: str) -> str:
    """Validate a commit hash before it goes into a URL.

    Args:
        value: Full or abbreviated commit hash as given by the caller.

    Returns:
        The hash with surrounding whitespace removed.

    Raises:
        AgentToolsError: If the value is not a hexadecimal hash.
    """
    cleaned = value.strip()
    if not _COMMIT.fullmatch(cleaned):
        raise AgentToolsError(f"'{value}' is not a valid commit hash.")
    return cleaned


def _timestamp(source: JsonValue, key: str) -> str | None:
    """Convert one of Bitbucket's millisecond timestamps to ISO 8601.

    Args:
        source: Decoded JSON object holding the timestamp.
        key: Name of the timestamp field.

    Returns:
        The UTC time in ISO 8601, or None when absent.
    """
    stamp = number(source, key)
    if stamp is None:
        return None
    seconds = stamp if stamp < _SECONDS_CUTOFF else stamp / 1000
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat(timespec="seconds")


def _first_link(source: JsonObject) -> str | None:
    """Read the browser URL out of an object's ``links.self`` list.

    Args:
        source: Decoded JSON object that may carry links.

    Returns:
        The first self link, or None.
    """
    links = source.get("links")
    own = objects(links.get("self")) if isinstance(links, dict) else []
    return text(own[0], "href") if own else None


def _build(item: JsonObject) -> BuildStatus:
    """Build one build result from the server's entry.

    Older servers send only state, key, name, url, description and
    ``dateAdded``; newer ones add test counts, duration and more.

    Args:
        item: One decoded build status object.

    Returns:
        The build result.
    """
    tests = item.get("testResults")
    duration = number(item, "duration")
    return BuildStatus(
        state=text(item, "state") or "UNKNOWN",
        name=text(item, "name") or text(item, "key"),
        key=text(item, "key"),
        url=text(item, "url"),
        description=text(item, "description"),
        build_number=text(item, "buildNumber"),
        ref=text(item, "ref"),
        updated=_timestamp(item, "updatedDate") or _timestamp(item, "dateAdded"),
        duration_seconds=duration / 1000 if duration is not None else None,
        tests=(
            TestResults(
                successful=number(tests, "successful") or 0,
                failed=number(tests, "failed") or 0,
                skipped=number(tests, "skipped") or 0,
            )
            if isinstance(tests, dict)
            else None
        ),
    )


def _strings(source: JsonValue) -> list[str]:
    """Return the strings inside a decoded JSON array.

    Args:
        source: Decoded JSON value expected to be an array of strings.

    Returns:
        The array's string members; empty if the value is not an array.
    """
    return [item for item in source if isinstance(item, str)] if isinstance(source, list) else []


def _ref_matcher(source: JsonValue) -> str | None:
    """Describe a required-build check's branch matcher in a few words.

    Args:
        source: Decoded ``refMatcher`` or ``exemptRefMatcher`` object.

    Returns:
        Such as "main" or "pattern: release/*", "any branch", or None if absent.
    """
    if not isinstance(source, dict):
        return None
    kind = text(source, "type", "id")
    shown = text(source, "displayId") or text(source, "id")
    if kind == "ANY_REF":
        return "any branch"
    if kind in (None, "BRANCH") or not shown:
        return shown
    return f"{kind.lower().replace('_', ' ')}: {shown}"


def _short_ids(source: JsonValue) -> list[str]:
    """List the abbreviated hashes of a decoded array of commits.

    Args:
        source: Decoded JSON array of commit objects.

    Returns:
        Each commit's short hash, or its full hash when no short one is given.
    """
    return [text(c, "displayId") or text(c, "id") or "" for c in objects(source)]


def _activity(item: JsonObject) -> Activity:
    """Build one history event from the server's activity entry.

    Args:
        item: One decoded pull request activity.

    Returns:
        The event.
    """
    comment = item.get("comment")
    replies = value(comment, "comments")
    return Activity(
        id=number(item, "id"),
        action=text(item, "action") or "UNKNOWN",
        user=text(item, "user", "displayName") or text(item, "user", "name"),
        created=_timestamp(item, "createdDate"),
        comment=text(comment, "text"),
        comment_id=number(comment, "id"),
        comment_action=text(item, "commentAction"),
        file=text(item, "commentAnchor", "path") or text(comment, "anchor", "path"),
        line=number(item, "commentAnchor", "line") or number(comment, "anchor", "line"),
        replies=len(replies) if isinstance(replies, list) else 0,
        commits_added=_short_ids(value(item, "added", "commits")),
        commits_removed=_short_ids(value(item, "removed", "commits")),
    )


class BitbucketClient:
    """Read operations on Bitbucket projects and pull requests, returning typed results."""

    def __init__(self, core: ApiClient, settings: BitbucketSettings) -> None:
        """Create the client.

        Args:
            core: API adapter connected to Bitbucket's host.
            settings: Bitbucket module settings.
        """
        self._core = core
        self._settings = settings
        self._api = f"{settings.path}/rest/api/1.0"
        self._builds = f"{settings.path}/rest/build-status/1.0"
        self._required = f"{settings.path}/rest/required-builds/latest"
        self._jira = f"{settings.path}/rest/jira/latest"
        self._search = f"{settings.path}/rest/search/1.0/search"
        self._branch_utils = f"{settings.path}/rest/branch-utils/latest"
        self._insights = f"{settings.path}/rest/insights/latest"
        self._default_project = settings.default_project
        self._user_slug = settings.user_slug

    @property
    def settings(self) -> BitbucketSettings:
        """The Bitbucket module settings this client was built with."""
        return self._settings

    @property
    def default_project(self) -> str | None:
        """Project key used when a call names no project, if one is set."""
        return self._default_project

    def _project(self, project: str | None) -> str:
        """Pick the project for a call: the one given, else the default.

        Args:
            project: Project key from the caller, or None.

        Returns:
            The validated project key.

        Raises:
            AgentToolsError: If no project is given and none is set as default.
        """
        chosen = project.strip() if project else self._default_project
        if not chosen:
            raise AgentToolsError(
                "No project was given and no default project is set. Pass a project key, "
                "call bitbucket_set_default_project, or set default_project under "
                "[bitbucket] in the config. bitbucket_list_projects shows the keys."
            )
        return _name(chosen, "project key")

    def _limit(self, max_results: int | None) -> int:
        """Clamp a requested row count to what one page may hold.

        Args:
            max_results: Requested row cap, or None for the configured default.

        Returns:
            A page size between 1 and the limit.
        """
        return max(1, min(max_results or self._settings.default_max_results, MAX_RESULTS_LIMIT))

    def _repo(self, project: str | None, repository: str) -> tuple[str, str]:
        """Pick and validate the project key and repository slug for a call.

        Args:
            project: Project key, or None for the default project.
            repository: Repository slug.

        Returns:
            The project key and repository slug.

        Raises:
            AgentToolsError: If either is invalid or no project is known.
        """
        return self._project(project), _name(repository, "repository slug")

    def repository_ref(self, project: str | None, repository: str) -> tuple[str, str]:
        """Resolve and validate what names one repository.

        Args:
            project: Project key, or None for the default project.
            repository: Repository slug.

        Returns:
            The project key and repository slug.

        Raises:
            AgentToolsError: If either is invalid or no project is known.
        """
        return self._repo(project, repository)

    def _pull_path(self, project: str | None, repository: str, pull_request_id: int) -> str:
        """Build the API path of one pull request.

        Args:
            project: Project key, or None for the default project.
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.

        Returns:
            The path, without a trailing slash.

        Raises:
            AgentToolsError: If a part is invalid.
        """
        key, slug, number = self.pull_request_ref(project, repository, pull_request_id)
        return f"{self._api}/projects/{key}/repos/{slug}/pull-requests/{number}"

    async def _page(
        self, path: str, params: dict[str, str | int], what: str
    ) -> tuple[list[JsonObject], bool]:
        """Fetch one page of a paged resource.

        Args:
            path: API path of the resource.
            params: Query parameters, including ``limit``.
            what: Name of the response, used in error messages.

        Returns:
            The page's items, and whether the server has more.

        Raises:
            AgentToolsError: If the request fails.
        """
        body = as_object(await self._core.get(path, params=params), what)
        return objects(body.get("values")), body.get("isLastPage") is False

    @property
    def dry_run(self) -> bool:
        """True while the adapter blocks writes."""
        return self._core.dry_run

    def pull_request_ref(
        self, project: str | None, repository: str, pull_request_id: int
    ) -> tuple[str, str, int]:
        """Resolve and validate what names one pull request.

        Args:
            project: Project key, or None for the default project.
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.

        Returns:
            The project key, repository slug and number.

        Raises:
            AgentToolsError: If a part is invalid or no project is known.
        """
        if pull_request_id < 1:
            raise AgentToolsError(f"{pull_request_id} is not a valid pull request number.")
        key, slug = self._repo(project, repository)
        return key, slug, pull_request_id

    def pull_request_url(self, project: str, repository: str, pull_request_id: int) -> str:
        """Build the browser URL of a pull request.

        Args:
            project: Project key.
            repository: Repository slug.
            pull_request_id: Pull request number.

        Returns:
            The address of the pull request's overview page.
        """
        return (
            f"{self.base_url}/projects/{project}/repos/{repository}/pull-requests/"
            f"{pull_request_id}/overview"
        )

    def commit_url(self, project: str, repository: str, commit: str) -> str:
        """Build the browser URL of a commit.

        Args:
            project: Project key.
            repository: Repository slug.
            commit: Commit hash.

        Returns:
            The address of the commit's page.
        """
        return f"{self.base_url}/projects/{project}/repos/{repository}/commits/{commit}"

    async def pull_request_head(
        self, repository: str, pull_request_id: int, project: str | None = None
    ) -> tuple[str, str | None]:
        """Find a pull request's latest commit and the ref it comes from.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.

        Returns:
            The commit hash, and the source branch's full ref when Bitbucket gives it.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        pull = as_object(await self._core.get(base), "pull request")
        commit = text(pull, "fromRef", "latestCommit")
        if not commit:
            raise AgentToolsError("Bitbucket did not give the pull request's latest commit.")
        return commit, text(pull, "fromRef", "id")

    async def report_build(
        self, project: str, repository: str, commit: str, payload: dict[str, JsonValue]
    ) -> WriteOutcome:
        """Store a build status on a commit (blocked when dry-run is on).

        Uses the per-repository resource Bitbucket 7.14 added, which takes the
        richer fields (duration, ref, test counts). A later status with the
        same key replaces this one.

        Args:
            project: Project key.
            repository: Repository slug.
            commit: Full commit hash.
            payload: The body, from ``reports.build_payload``.

        Returns:
            The write outcome.

        Raises:
            AgentToolsError: If the repository or commit is unknown, the server
                is too old, or the request fails.
        """
        key, slug = self._repo(project, repository)
        try:
            return await self._core.write(
                "POST", f"{self._api}/projects/{key}/repos/{slug}/commits/{commit}/builds", payload
            )
        except NotFoundError as exc:
            raise AgentToolsError(
                f"Bitbucket found no commit {commit} in {key}/{slug} (or it is older than 7.14, "
                "which added this way of reporting builds)."
            ) from exc

    async def report_insights(
        self,
        project: str,
        repository: str,
        commit: str,
        report_key: str,
        report: dict[str, JsonValue],
        annotations: list[JsonValue],
    ) -> tuple[WriteOutcome, WriteOutcome | None]:
        """Replace a Code Insights report on a commit, with its annotations.

        Bitbucket does not de-duplicate annotations, so the report with this
        key is deleted first (which deletes its annotations), then created,
        then its annotations are added in one request. All three are writes.

        Args:
            project: Project key.
            repository: Repository slug.
            commit: Full commit hash.
            report_key: The report's key.
            report: The report body, from ``reports.report_payload``.
            annotations: The annotations, from ``reports.annotations_payload``.

        Returns:
            The report's write outcome, and the annotations' (None when there are none).

        Raises:
            AgentToolsError: If the server has no Code Insights, the repository or
                commit is unknown, or a request fails.
        """
        key, slug = self._repo(project, repository)
        base = (
            f"{self._insights}/projects/{key}/repos/{slug}/commits/{commit}/reports/"
            f"{quote(report_key, safe='')}"
        )
        try:
            await self._core.write("DELETE", base, {})
        except NotFoundError:
            pass  # No report with this key yet.
        try:
            outcome = await self._core.write("PUT", base, report)
        except NotFoundError as exc:
            raise AgentToolsError(
                f"Bitbucket found no commit {commit} in {key}/{slug}, or has no Code Insights "
                "(added in 5.15)."
            ) from exc
        if not annotations:
            return outcome, None
        added = await self._core.write("POST", f"{base}/annotations", {"annotations": annotations})
        return outcome, added

    async def get_code_insights(
        self,
        project: str,
        repository: str,
        commit: str,
        report_key: str | None = None,
        max_findings: int = MAX_RESULTS_LIMIT,
    ) -> CodeInsights:
        """Read the Code Insights reports on a commit, and their findings.

        Args:
            project: Project key.
            repository: Repository slug.
            commit: Full commit hash.
            report_key: Only this report and its findings, or None for all.
            max_findings: Most findings to return, most severe first (1 to 1,000).

        Returns:
            The reports and findings.

        Raises:
            AgentToolsError: If the server has no Code Insights or a request fails.
        """
        key, slug = self._repo(project, repository)
        base = f"{self._insights}/projects/{key}/repos/{slug}/commits/{commit}"
        try:
            reports, _ = await self._page(f"{base}/reports", {"limit": 100}, "insight reports")
            params: dict[str, str | int] = {"key": report_key} if report_key else {}
            found = await self._core.get(f"{base}/annotations", params=params or None)
        except NotFoundError as exc:
            raise AgentToolsError(
                f"Bitbucket found no commit {commit} in {key}/{slug}, or has no Code Insights "
                "(added in 5.15)."
            ) from exc
        if report_key:
            reports = [r for r in reports if text(r, "key") == report_key]
        shown = [
            InsightReport(
                key=text(item, "key") or "",
                title=text(item, "title"),
                result=text(item, "result"),
                reporter=text(item, "reporter"),
                details=text(item, "details"),
                link=text(item, "link"),
                created=_timestamp(item, "createdDate"),
                data=[
                    InsightReportField(title=text(field, "title") or "", value=field.get("value"))
                    for field in objects(item.get("data"))
                ],
            )
            for item in reports
        ]
        order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
        findings = sorted(
            (
                InsightFinding(
                    report_key=text(item, "reportKey"),
                    severity=text(item, "severity"),
                    type=text(item, "type"),
                    path=text(item, "path"),
                    line=number(item, "line"),
                    message=text(item, "message") or "",
                    link=text(item, "link"),
                )
                for item in objects(value(found, "annotations"))
            ),
            key=lambda f: (order.get(f.severity or "", 3), f.path or "", f.line or 0),
        )
        cap = max(1, min(max_findings, 1000))
        return CodeInsights(
            commit=commit,
            reports=shown,
            findings_total=len(findings),
            findings=findings[:cap],
            truncated=len(findings) > cap,
        )

    async def user_slug(self, required: bool = True) -> str | None:
        """Find the signed-in user's slug, asking Bitbucket once per server run.

        Bitbucket's REST API 1.0 has no "who am I" resource. The user name
        comes from the ``X-AUSERNAME`` header Bitbucket puts on its REST
        responses; if none has been seen yet, one cheap REST request is made
        to get it. Failing that, the ``applinks/whoami`` servlet is asked
        (it ignores bearer tokens on 10.2.8 and sends no such header). The
        name's slug is then looked up.
        ``user_slug`` under ``[bitbucket]`` skips all of this.

        Args:
            required: Raise when the user cannot be found, instead of returning None.

        Returns:
            The slug, or None when it is unknown and not required.

        Raises:
            AgentToolsError: If it is required and cannot be found.
        """
        if self._user_slug is None:
            try:
                if self._core.username is None:
                    # Any REST answer names the signed-in user in its headers.
                    await self._core.get(f"{self._api}/application-properties")
                name = (
                    self._core.username
                    or (
                        await self._core.get_text(
                            f"{self._settings.path}/plugins/servlet/applinks/whoami"
                        )
                    ).strip()
                )
                if name:
                    found = await self._core.get(f"{self._api}/users/{quote(name, safe='')}")
                    self._user_slug = text(found, "slug") or name
            except AgentToolsError:
                if required:
                    raise
        if self._user_slug is None and required:
            raise AgentToolsError(
                "Bitbucket did not say who the access token belongs to, so the review cannot "
                "be recorded. Set user_slug under [bitbucket] in the config to your Bitbucket "
                "user slug (shown in your profile URL) and restart the server."
            )
        return self._user_slug

    @property
    def base_url(self) -> str:
        """Browser base URL of this Bitbucket instance."""
        return f"{self._core.base_url}{self._settings.path}"

    def _summary_fields(self, pull: JsonObject) -> dict[str, object]:
        """Collect the fields shared by the compact and full views.

        Args:
            pull: One decoded pull request object from the API.

        Returns:
            Keyword arguments for ``PullRequestSummary``.
        """
        target = pull.get("toRef")
        return {
            "project": text(target, "repository", "project", "key") or "",
            "repository": text(target, "repository", "slug") or "",
            "id": number(pull, "id") or 0,
            "title": text(pull, "title") or "",
            "state": text(pull, "state") or "UNKNOWN",
            "author": text(pull, "author", "user", "displayName"),
            "source_branch": text(pull, "fromRef", "displayId"),
            "target_branch": text(target, "displayId"),
            "reviewers": [
                Reviewer(
                    name=text(item, "user", "displayName") or text(item, "user", "name") or "",
                    status=text(item, "status") or "UNAPPROVED",
                )
                for item in objects(pull.get("reviewers"))
            ],
            "comment_count": number(pull, "properties", "commentCount") or 0,
            "open_task_count": number(pull, "properties", "openTaskCount") or 0,
            "updated": _timestamp(pull, "updatedDate"),
            "url": _first_link(pull),
        }

    async def server_version(self) -> str | None:
        """Fetch the Bitbucket server version.

        Returns:
            The version string, or None if the server does not report one.

        Raises:
            AgentToolsError: If the request fails.
        """
        return text(await self._core.get(f"{self._api}/application-properties"), "version")

    async def list_pull_requests(
        self, role: str = "reviewer", state: str = "open", max_results: int | None = None
    ) -> PullRequestList:
        """List pull requests across all repositories that involve the user.

        Args:
            role: The user's role: reviewer, author or participant.
            state: open, merged, declined or all.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The pull requests, newest first.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        chosen_role = _choice(role, ROLES, "role")
        chosen_state = _choice(state, STATES, "state")
        params: dict[str, str | int] = {
            "role": chosen_role.upper(),
            "limit": self._limit(max_results),
            "order": "NEWEST",
        }
        if chosen_state != "all":
            params["state"] = chosen_state.upper()
        items, more = await self._page(
            f"{self._api}/dashboard/pull-requests", params, "pull request list"
        )
        pulls = [PullRequestSummary.model_validate(self._summary_fields(item)) for item in items]
        return PullRequestList(
            role=chosen_role,
            state=chosen_state,
            returned=len(pulls),
            more_available=more,
            pull_requests=pulls,
        )

    @property
    def task_source(self) -> str:
        """The vault property pull request keys are kept under."""
        return "bitbucket"

    def _review_task(self, pull: JsonObject, done: bool) -> SourcedTask:
        """Build the task view of a pull request awaiting the user's review.

        Args:
            pull: One decoded pull request.
            done: Whether the review is no longer needed.

        Returns:
            The task, keyed ``PROJECT/repository#id``.
        """
        fields = self._summary_fields(pull)
        key = f"{fields['project']}/{fields['repository']}#{fields['id']}"
        state = str(fields["state"])
        return SourcedTask(
            source=self.task_source,
            key=key,
            title=f"Review: {fields['title'] or key}",
            status="done" if done else "open",
            done=done,
            url=str(fields["url"]) if fields["url"] else None,
            source_status=state,
        )

    async def my_open_tasks(self) -> list[SourcedTask]:
        """Open pull requests that wait on the user's review, as tasks for the Obsidian sync.

        Returns:
            Up to 100 tasks, newest first.

        Raises:
            AgentToolsError: If the request fails.
        """
        params: dict[str, str | int] = {
            "role": "REVIEWER",
            "state": "OPEN",
            "participantStatus": "UNAPPROVED",
            "limit": 100,
            "order": "NEWEST",
        }
        items, _ = await self._page(
            f"{self._api}/dashboard/pull-requests", params, "pull request list"
        )
        return [self._review_task(item, done=False) for item in items]

    async def tasks_by_key(self, keys: Sequence[str]) -> dict[str, SourcedTask]:
        """Look pull requests up by key, to see whether a review is still wanted.

        A review is finished once the pull request is merged or declined, or the user has
        approved it or marked it as needing work.

        Args:
            keys: Keys written ``PROJECT/repository#42``; others are ignored.

        Returns:
            The pull requests found, by key; ones that no longer exist are left out.

        Raises:
            AgentToolsError: If a request fails for any reason but not finding it.
        """
        me = await self.user_slug(required=False)
        found: dict[str, SourcedTask] = {}
        for key in sorted(set(keys)):
            match = _TASK_KEY.fullmatch(key)
            if match is None:
                continue
            path = self._pull_path(match["project"], match["repository"], int(match["id"]))
            try:
                pull = as_object(await self._core.get(path), "pull request")
            except NotFoundError:
                continue
            mine = [
                text(item, "status")
                for item in objects(pull.get("reviewers"))
                if me and me in (text(item, "user", "slug"), text(item, "user", "name"))
            ]
            reviewed = bool(mine) and mine[0] in _REVIEWED
            done = text(pull, "state") != "OPEN" or reviewed
            task = self._review_task(pull, done=done)
            found[task.key] = task
        return found

    async def list_projects(
        self, name: str | None = None, max_results: int | None = None
    ) -> ProjectList:
        """List the projects the user can see.

        Args:
            name: Only projects whose name contains this text, or None for all.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The matching projects.

        Raises:
            AgentToolsError: If the request fails.
        """
        params: dict[str, str | int] = {"limit": self._limit(max_results)}
        if name and name.strip():
            params["name"] = name.strip()
        items, more = await self._page(f"{self._api}/projects", params, "project list")
        projects = [
            Project(
                key=text(item, "key") or "",
                name=text(item, "name") or "",
                description=text(item, "description"),
                url=_first_link(item),
            )
            for item in items
        ]
        return ProjectList(returned=len(projects), more_available=more, projects=projects)

    async def set_default_project(self, project: str) -> DefaultProject:
        """Make a project the default for the rest of this server run.

        The project is looked up first, so a wrong key is caught here rather
        than on the next call.

        Args:
            project: Project key.

        Returns:
            The project now used by default.

        Raises:
            AgentToolsError: If the key is invalid or the project cannot be read.
        """
        key = _name(project, "project key")
        found = as_object(await self._core.get(f"{self._api}/projects/{key}"), "project")
        self._default_project = text(found, "key") or key
        return DefaultProject(
            key=self._default_project,
            name=text(found, "name"),
            message=(
                f"{self._default_project} is the default Bitbucket project until the server "
                "restarts. To keep it, set default_project under [bitbucket] in the config."
            ),
        )

    async def list_repositories(
        self, project: str | None = None, max_results: int | None = None
    ) -> RepositoryList:
        """List the repositories in a project.

        Args:
            project: Project key, or None for the default project.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The repositories.

        Raises:
            AgentToolsError: If no project is known or the request fails.
        """
        key = self._project(project)
        items, more = await self._page(
            f"{self._api}/projects/{key}/repos",
            {"limit": self._limit(max_results)},
            "repository list",
        )
        repositories = [
            Repository(
                project=text(item, "project", "key") or key,
                slug=text(item, "slug") or "",
                name=text(item, "name") or "",
                description=text(item, "description"),
                url=_first_link(item),
            )
            for item in items
        ]
        return RepositoryList(
            project=key, returned=len(repositories), more_available=more, repositories=repositories
        )

    async def list_repository_pull_requests(
        self,
        repository: str,
        project: str | None = None,
        state: str = "open",
        filter_text: str | None = None,
        max_results: int | None = None,
    ) -> RepositoryPullRequests:
        """List the pull requests in one repository, whoever is involved.

        Args:
            repository: Repository slug.
            project: Project key, or None for the default project.
            state: open, merged, declined or all.
            filter_text: Only pull requests whose title or description contains this text.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The pull requests, newest first.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        key = self._project(project)
        slug = _name(repository, "repository slug")
        chosen_state = _choice(state, STATES, "state")
        params: dict[str, str | int] = {
            "state": chosen_state.upper(),
            "order": "NEWEST",
            "limit": self._limit(max_results),
        }
        if filter_text and filter_text.strip():
            params["filterText"] = filter_text.strip()
        items, more = await self._page(
            f"{self._api}/projects/{key}/repos/{slug}/pull-requests", params, "pull request list"
        )
        pulls = [PullRequestSummary.model_validate(self._summary_fields(item)) for item in items]
        return RepositoryPullRequests(
            project=key,
            repository=slug,
            state=chosen_state,
            returned=len(pulls),
            more_available=more,
            pull_requests=pulls,
        )

    async def get_pull_request_commits(
        self,
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_results: int | None = None,
    ) -> PullRequestCommits:
        """List the commits in a pull request.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The commits, newest first.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        items, more = await self._page(
            f"{base}/commits", {"limit": self._limit(max_results)}, "commit list"
        )
        commits = [
            Commit(
                id=text(item, "id") or "",
                short_id=text(item, "displayId"),
                author=text(item, "author", "displayName") or text(item, "author", "name"),
                authored=_timestamp(item, "authorTimestamp"),
                message=text(item, "message") or "",
            )
            for item in items
        ]
        return PullRequestCommits(returned=len(commits), more_available=more, commits=commits)

    async def get_pull_request_changes(
        self,
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_results: int | None = None,
    ) -> PullRequestChanges:
        """List the files a pull request changes.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The changed files.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        items, more = await self._page(
            f"{base}/changes", {"limit": self._limit(max_results)}, "change list"
        )
        files = [
            ChangedFile(
                path=text(item, "path", "toString") or "",
                change=text(item, "type") or "UNKNOWN",
                previous_path=text(item, "srcPath", "toString"),
            )
            for item in items
        ]
        return PullRequestChanges(returned=len(files), more_available=more, files=files)

    async def get_pull_request_diff(
        self,
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        context_lines: int = 3,
        max_chars: int = DEFAULT_DIFF_CHARS,
    ) -> PullRequestDiff:
        """Fetch the unified diff of a pull request, cut to a size an agent can read.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.
            context_lines: Unchanged lines to show around each change.
            max_chars: Longest diff to return, limited to 100,000 characters.

        Returns:
            The diff text and whether it was cut.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        whole = await self._core.get_text(
            f"{base}.diff", params={"contextLines": max(0, min(context_lines, 50))}
        )
        limit = max(1, min(max_chars, MAX_DIFF_CHARS))
        return PullRequestDiff(
            diff=whole[:limit], total_chars=len(whole), truncated=len(whole) > limit
        )

    async def search_code(
        self,
        query: str,
        project: str | None = None,
        repository: str | None = None,
        max_results: int | None = None,
    ) -> CodeSearchResult:
        """Search file contents across repositories.

        This uses the endpoint Bitbucket's own search page calls. Atlassian
        does not document it, so the response is read defensively and a
        server without it is reported plainly. The default project is not
        applied: a search covers everything unless a project is given.

        Args:
            query: Search text, which may use Bitbucket's search modifiers.
            project: Only search this project (adds a ``project:`` modifier).
            repository: Only search this repository (adds a ``repo:`` modifier).
            max_results: File cap; defaults to the configured value, limited to 100.

        Returns:
            The matching files with their matching lines.

        Raises:
            AgentToolsError: If the query is empty, search is unavailable, or the request fails.
        """
        terms = query.strip()
        if not terms:
            raise AgentToolsError("The search query is empty.")
        if project and project.strip():
            terms = f"{terms} project:{_name(project, 'project key')}"
        if repository and repository.strip():
            terms = f"{terms} repo:{_name(repository, 'repository slug')}"
        payload: dict[str, JsonValue] = {
            "query": terms,
            "entities": {"code": {}},
            "limits": {"primary": self._limit(max_results), "secondary": 10},
        }
        try:
            body = as_object(await self._core.query(self._search, payload), "search")
        except NotFoundError as exc:
            raise AgentToolsError(
                "This Bitbucket did not answer at its search address. Code search uses an "
                "endpoint Atlassian does not document (rest/search/1.0/search); it may be "
                "missing from this version or switched off."
            ) from exc
        except ApiError as exc:
            if exc.status < 500:
                raise
            raise AgentToolsError(
                f"Bitbucket's code search is unavailable right now (HTTP {exc.status}). Its "
                "search index is probably down or being rebuilt, which also breaks the search "
                "page in the browser; a Bitbucket administrator has to fix it. Tell the user. "
                "Do not try to reproduce the search by listing or reading repositories one "
                "by one."
            ) from exc
        code = body.get("code")
        hits = [self._code_hit(item) for item in objects(value(code, "values"))]
        return CodeSearchResult(
            query=terms,
            total=number(code, "count"),
            returned=len(hits),
            more_available=isinstance(code, dict) and code.get("isLastPage") is False,
            hits=hits,
        )

    def _code_hit(self, item: JsonObject) -> CodeHit:
        """Build one search hit from the server's entry for a file.

        Args:
            item: One decoded entry of the search response.

        Returns:
            The hit, with highlighting markup removed from its lines.
        """
        project = text(item, "repository", "project", "key") or ""
        slug = text(item, "repository", "slug") or ""
        file = text(item, "file") or ""
        lines: list[CodeLine] = []
        contexts = item.get("hitContexts")
        for group in contexts if isinstance(contexts, list) else []:
            for entry in objects(group):
                lines.append(
                    CodeLine(
                        line=number(entry, "line"),
                        text=html.unescape(_HIGHLIGHT.sub("", text(entry, "text") or "")),
                    )
                )
        return CodeHit(
            project=project,
            repository=slug,
            file=file,
            hit_count=number(item, "hitCount"),
            lines=lines[:MAX_LINES_PER_HIT],
            url=(
                f"{self.base_url}/projects/{project}/repos/{slug}/browse/{file}"
                if project and slug and file
                else None
            ),
        )

    async def get_pull_request(
        self,
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_comments: int = 10,
    ) -> PullRequestDetail:
        """Fetch one pull request with its description, recent comments and builds.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.
            max_comments: How many of the newest comments to include.

        Returns:
            The pull request detail.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        pull = as_object(await self._core.get(base), "pull request")
        latest_commit = text(pull, "fromRef", "latestCommit")

        comments: list[PullRequestComment] = []
        if max_comments > 0:
            activities = as_object(
                await self._core.get(f"{base}/activities", params={"limit": _ACTIVITY_PAGE}),
                "pull request activity",
            )
            newest_first = [
                item
                for item in objects(activities.get("values"))
                if text(item, "action") == "COMMENTED" and isinstance(item.get("comment"), dict)
            ][:max_comments]
            comments = [
                PullRequestComment(
                    id=number(item, "comment", "id"),
                    author=text(item, "comment", "author", "displayName"),
                    created=_timestamp(item.get("comment"), "createdDate"),
                    text=text(item, "comment", "text") or "",
                    file=text(item, "commentAnchor", "path"),
                    line=number(item, "commentAnchor", "line"),
                )
                for item in reversed(newest_first)
            ]

        builds: list[BuildStatus] = []
        builds_available = latest_commit is not None and self._settings.ci
        if latest_commit is not None and self._settings.ci:
            try:
                statuses = await self._core.get(f"{self._builds}/commits/{latest_commit}")
            except NotFoundError, ApiError:
                builds_available = False
            else:
                builds = [
                    _build(item)
                    for item in objects(as_object(statuses, "build status").get("values"))
                ]

        return PullRequestDetail.model_validate(
            {
                **self._summary_fields(pull),
                "description": text(pull, "description"),
                "created": _timestamp(pull, "createdDate"),
                "latest_commit": latest_commit,
                "comments": comments,
                "builds": builds,
                "builds_available": builds_available,
            }
        )

    async def get_commit_builds(
        self, commit_id: str, max_results: int | None = None
    ) -> CommitBuilds:
        """Fetch the build results CI servers reported for a commit.

        Build results are stored per commit, not per repository, so no
        project or repository is needed.

        Args:
            commit_id: Full or abbreviated commit hash.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            Totals by state, and the builds, newest first.

        Raises:
            AgentToolsError: If the hash is invalid or the request fails.
        """
        commit = _commit(commit_id)
        stats = as_object(
            await self._core.get(f"{self._builds}/commits/stats/{commit}"), "build statistics"
        )
        items, more = await self._page(
            f"{self._builds}/commits/{commit}",
            {"limit": self._limit(max_results), "orderBy": "NEWEST"},
            "build status",
        )
        builds = [_build(item) for item in items]
        return CommitBuilds(
            commit=commit,
            counts=BuildCounts(
                successful=number(stats, "successful") or 0,
                failed=number(stats, "failed") or 0,
                in_progress=number(stats, "inProgress") or 0,
                cancelled=number(stats, "cancelled") or 0,
                unknown=number(stats, "unknown") or 0,
            ),
            returned=len(builds),
            more_available=more,
            builds=builds,
        )

    async def list_required_builds(
        self, repository: str, project: str | None = None, max_results: int | None = None
    ) -> RequiredBuildList:
        """List the merge checks that need green builds before a merge.

        Args:
            repository: Repository slug.
            project: Project key, or None for the default project.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The configured checks.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        key, slug = self._repo(project, repository)
        try:
            items, more = await self._page(
                f"{self._required}/projects/{key}/repos/{slug}/conditions",
                {"limit": self._limit(max_results)},
                "required builds",
            )
        except NotFoundError as exc:
            raise AgentToolsError(
                f"Bitbucket found no required-builds settings for {key}/{slug}. Either the "
                "repository does not exist or this Bitbucket is older than 7.14, which added "
                "required builds."
            ) from exc
        checks = [
            RequiredBuild(
                id=number(item, "id"),
                build_keys=_strings(item.get("buildParentKeys")),
                branches=_ref_matcher(item.get("refMatcher")),
                exempt_branches=_ref_matcher(item.get("exemptRefMatcher")),
            )
            for item in items
        ]
        return RequiredBuildList(
            project=key, repository=slug, returned=len(checks), more_available=more, checks=checks
        )

    async def get_deployment(
        self,
        repository: str,
        commit_id: str,
        deployment_key: str,
        environment_key: str,
        sequence_number: int,
        project: str | None = None,
    ) -> Deployment:
        """Fetch one deployment a CI or CD server reported against a commit.

        Bitbucket offers no way to list deployments, only to fetch one by its
        three identifiers, which come from the CI or CD server.

        Args:
            repository: Repository slug.
            commit_id: Commit the deployment delivered.
            deployment_key: Deployment key.
            environment_key: Environment key.
            sequence_number: Run number of the deployment.
            project: Project key, or None for the default project.

        Returns:
            The deployment.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        key, slug = self._repo(project, repository)
        commit = _commit(commit_id)
        if not deployment_key.strip() or not environment_key.strip():
            raise AgentToolsError("A deployment needs both its key and its environment key.")
        try:
            found = as_object(
                await self._core.get(
                    f"{self._api}/projects/{key}/repos/{slug}/commits/{commit}/deployments",
                    params={
                        "key": deployment_key.strip(),
                        "environmentKey": environment_key.strip(),
                        "deploymentSequenceNumber": sequence_number,
                    },
                ),
                "deployment",
            )
        except NotFoundError as exc:
            raise AgentToolsError(
                f"No deployment '{deployment_key}' to '{environment_key}' (run "
                f"{sequence_number}) is recorded against commit {commit} in {key}/{slug}. "
                "Bitbucket cannot list deployments, so check the identifiers on the CI or CD "
                "server; deployments also need Bitbucket 7.16 or later."
            ) from exc
        environment = found.get("environment")
        return Deployment(
            key=text(found, "key") or deployment_key.strip(),
            name=text(found, "displayName"),
            description=text(found, "description"),
            sequence_number=number(found, "deploymentSequenceNumber"),
            state=text(found, "state") or "UNKNOWN",
            environment=(
                DeploymentEnvironment(
                    key=text(environment, "key") or environment_key.strip(),
                    name=text(environment, "displayName"),
                    type=text(environment, "type"),
                    url=text(environment, "url"),
                )
                if isinstance(environment, dict)
                else None
            ),
            from_commit=text(found, "fromCommit", "id"),
            to_commit=text(found, "toCommit", "id"),
            url=text(found, "url"),
            updated=_timestamp(found, "lastUpdated"),
        )

    async def get_merge_status(
        self, repository: str, pull_request_id: int, project: str | None = None
    ) -> MergeStatus:
        """Check whether a pull request can be merged now, and what blocks it.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.

        Returns:
            Whether it can merge, conflicts, and each blocking merge check.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        try:
            body = as_object(await self._core.get(f"{base}/merge"), "merge status")
        except ApiError as exc:
            if exc.status != HTTPStatus.CONFLICT:
                raise
            # Bitbucket answers 409 for a pull request that is already merged or declined.
            return MergeStatus(can_merge=False, conflicted=False, note=str(exc))
        return MergeStatus(
            can_merge=body.get("canMerge") is True,
            conflicted=body.get("conflicted") is True,
            outcome=text(body, "outcome"),
            vetoes=[
                MergeVeto(
                    summary=text(item, "summaryMessage") or "Blocked by a merge check.",
                    detail=text(item, "detailedMessage"),
                )
                for item in objects(body.get("vetoes"))
            ],
        )

    async def get_pull_request_activity(
        self,
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        max_results: int | None = None,
    ) -> PullRequestActivity:
        """Fetch a pull request's history: pushes, comments, reviews and state changes.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The events, newest first.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        items, more = await self._page(
            f"{base}/activities", {"limit": self._limit(max_results)}, "pull request activity"
        )
        events = [_activity(item) for item in items]
        return PullRequestActivity(returned=len(events), more_available=more, activities=events)

    async def list_pull_request_tasks(
        self,
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        state: str = "open",
        max_results: int | None = None,
    ) -> PullRequestTasks:
        """List a pull request's tasks, which Bitbucket stores as blocker comments.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.
            state: open, resolved or all.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The tasks.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        chosen = _choice(state, TASK_STATES, "task state")
        base = self._pull_path(project, repository, pull_request_id)
        params: dict[str, str | int] = {"limit": self._limit(max_results)}
        if chosen != "all":
            params["state"] = chosen.upper()
        try:
            items, more = await self._page(f"{base}/blocker-comments", params, "task list")
        except NotFoundError as exc:
            raise AgentToolsError(
                f"Bitbucket could not list tasks on pull request {pull_request_id}. Either the "
                "pull request does not exist or this Bitbucket is older than 7.2, which moved "
                "tasks to blocker comments."
            ) from exc
        tasks = [
            PullRequestTask(
                id=number(item, "id"),
                text=text(item, "text") or "",
                state=text(item, "state") or "OPEN",
                author=text(item, "author", "displayName") or text(item, "author", "name"),
                created=_timestamp(item, "createdDate"),
                resolved_by=text(item, "resolver", "displayName"),
                resolved=_timestamp(item, "resolvedDate"),
            )
            for item in items
        ]
        return PullRequestTasks(state=chosen, returned=len(tasks), more_available=more, tasks=tasks)

    async def get_pull_request_issues(
        self, repository: str, pull_request_id: int, project: str | None = None
    ) -> PullRequestIssues:
        """List the Jira issues a pull request's commits and title mention.

        This needs Bitbucket's application link to Jira; without it the
        server has no such address.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.

        Returns:
            The linked issues.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        api_path = self._pull_path(project, repository, pull_request_id)
        path = f"{self._jira}{api_path.removeprefix(self._api)}/issues"
        try:
            found = await self._core.get(path)
        except NotFoundError as exc:
            raise AgentToolsError(
                f"Bitbucket could not list Jira issues for pull request {pull_request_id}. "
                "Either the pull request does not exist or this Bitbucket is not linked to Jira."
            ) from exc
        issues = [
            LinkedIssue(key=text(item, "key") or "", url=text(item, "url"))
            for item in objects(found)
            if text(item, "key")
        ]
        return PullRequestIssues(returned=len(issues), issues=issues)

    async def branch_model(
        self, repository: str, project: str | None = None
    ) -> tuple[dict[str, str], str | None, str | None]:
        """Read a repository's branching model: its branch types and main branches.

        Args:
            repository: Repository slug.
            project: Project key, or None for the default project.

        Returns:
            The prefix of each enabled branch type by lower-case type name, the
            development branch and the production branch (each a ref id or None). The
            prefixes are empty when the server has no model to give.

        Raises:
            AgentToolsError: If a parameter is invalid.
        """
        key, slug = self._repo(project, repository)
        try:
            model = await self._core.get(
                f"{self._branch_utils}/projects/{key}/repos/{slug}/branchmodel"
            )
        except NotFoundError, ApiError:
            return {}, None, None
        prefixes = {
            kind.casefold(): prefix
            for item in objects(value(model, "types"))
            if (kind := text(item, "id")) and (prefix := text(item, "prefix"))
        }
        return prefixes, text(model, "development", "refId"), text(model, "production", "refId")

    async def default_branch(self, repository: str, project: str | None = None) -> str:
        """Find a repository's default branch.

        Args:
            repository: Repository slug.
            project: Project key, or None for the default project.

        Returns:
            The branch's ref id, such as ``refs/heads/main``.

        Raises:
            AgentToolsError: If the repository has no default branch or the request fails.
        """
        key, slug = self._repo(project, repository)
        base = f"{self._api}/projects/{key}/repos/{slug}"
        try:
            found = await self._core.get(f"{base}/default-branch")
        except NotFoundError:
            found = await self._core.get(f"{base}/branches/default")
        ref = text(found, "id")
        if not ref:
            raise AgentToolsError(
                f"{key}/{slug} has no default branch (is it empty?). Pass start_point."
            )
        return ref

    async def branch_exists(self, repository: str, name: str, project: str | None = None) -> bool:
        """Tell whether a repository already has a branch of this exact name.

        Args:
            repository: Repository slug.
            name: Full branch name.
            project: Project key, or None for the default project.

        Returns:
            True if the branch exists.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        key, slug = self._repo(project, repository)
        body = await self._core.get(
            f"{self._api}/projects/{key}/repos/{slug}/branches",
            {"filterText": name, "limit": MAX_RESULTS_LIMIT},
        )
        return any(text(item, "displayId") == name for item in objects(value(body, "values")))

    async def create_branch(
        self,
        repository: str,
        branch_type: str,
        *,
        project: str | None = None,
        issue_key: str | None = None,
        name: str | None = None,
        summary: str | None = None,
        start_point: str | None = None,
    ) -> tuple[str, str, str | None, WriteOutcome]:
        """Create a branch named after the branching model (blocked when dry-run is on).

        The name is worked out and checked first, even in dry-run: the branch
        type must be one the repository's model allows, and the name must be
        valid and not taken.

        Args:
            repository: Repository slug.
            branch_type: ``feature``, ``bugfix``, ``hotfix``, ``release`` or ``custom``.
            project: Project key, or None for the default project.
            issue_key: Validated issue key to name the branch after.
            name: The name after the prefix, or for ``custom`` the whole name.
            summary: The issue's summary, used when ``name`` is left out.
            start_point: Branch, tag or commit to start from. None uses the model's
                production branch for a hotfix and its development branch otherwise,
                or the repository's default branch when the model names neither.

        Returns:
            The branch name, the start point, a note on anything assumed, and the write
            outcome.

        Raises:
            AgentToolsError: If the type or name is not allowed, the branch exists, or a
                request fails.
        """
        key, slug = self._repo(project, repository)
        prefixes, development, production = await self.branch_model(slug, key)
        note = None
        if not prefixes:
            prefixes = dict(DEFAULT_PREFIXES)
            note = (
                "The repository's branching model could not be read, so Bitbucket's default "
                "prefixes were used."
            )
        branch = branch_name(branch_type, prefixes, issue_key=issue_key, name=name, summary=summary)
        if start_point and start_point.strip():
            start = check_ref_name(start_point.strip())
        else:
            preferred = production if branch_type.strip().casefold() == "hotfix" else development
            start = preferred or development or await self.default_branch(slug, key)
        if await self.branch_exists(slug, branch, key):
            raise AgentToolsError(
                f"{key}/{slug} already has a branch named {branch}. Use it, or give another name."
            )
        outcome = await self._core.write(
            "POST",
            f"{self._api}/projects/{key}/repos/{slug}/branches",
            {"name": branch, "startPoint": start},
        )
        return branch, start, note, outcome

    def branch_url(self, project: str, repository: str, branch: str) -> str:
        """Build the browser URL of a branch's files.

        Args:
            project: Project key.
            repository: Repository slug.
            branch: Full branch name.

        Returns:
            The address of the repository's source view at that branch.
        """
        at = quote(f"refs/heads/{branch}", safe="")
        return f"{self.base_url}/projects/{project}/repos/{repository}/browse?at={at}"

    @staticmethod
    def branch_issue(branch: str) -> str | None:
        """Find the Jira issue key a branch is named after, if any.

        Args:
            branch: Branch name, such as ``feature/ABC-123-retry``.

        Returns:
            The key, such as ``ABC-123``, or None.
        """
        found = _BRANCH_ISSUE.search(branch)
        return found.group(1) if found else None

    @staticmethod
    def branch_title(branch: str) -> str:
        """Make a readable title from a branch name, for when no summary is known.

        Args:
            branch: Branch name, such as ``feature/ABC-123-retry-failed-uploads``.

        Returns:
            Such as ``ABC-123 retry failed uploads``.
        """
        last = branch.removeprefix("refs/heads/").rsplit("/", 1)[-1]
        issue = BitbucketClient.branch_issue(last)
        rest = last.removeprefix(issue).strip("-_") if issue and last.startswith(issue) else last
        words = re.sub(r"[-_]+", " ", rest).strip()
        if issue and last.startswith(issue):
            return f"{issue} {words}".strip()
        return words[:1].upper() + words[1:] if words else last

    async def _branch_ref(self, slug: str, key: str, branch: str, role: str) -> str:
        """Check a branch exists and give its full ref.

        Args:
            slug: Repository slug.
            key: Project key.
            branch: Branch name, with or without ``refs/heads/``.
            role: "source" or "target", for the message.

        Returns:
            The full ref, ``refs/heads/...``.

        Raises:
            AgentToolsError: If the name is invalid or no such branch exists.
        """
        name = check_ref_name(branch.strip().removeprefix("refs/heads/"))
        if not await self.branch_exists(slug, name, key):
            push = " Push it first." if role == "source" else ""
            raise AgentToolsError(f"{key}/{slug} has no branch named {name} (the {role}).{push}")
        return f"refs/heads/{name}"

    async def _default_reviewers(
        self, key: str, slug: str, source: str, target: str
    ) -> tuple[list[tuple[str, str | None]], str | None]:
        """Ask the default-reviewers plugin who must review a pull request from source to target.

        Args:
            key: Project key.
            slug: Repository slug.
            source: Source ref.
            target: Target ref.

        Returns:
            Their user names with their slugs, and a note if they could not be read.
        """
        try:
            repo = as_object(
                await self._core.get(f"{self._api}/projects/{key}/repos/{slug}"), "repository"
            )
            repo_id = number(repo, "id")
            found = await self._core.get(
                f"{self._settings.path}/rest/default-reviewers/latest/projects/{key}/repos/"
                f"{slug}/reviewers",
                params={
                    "sourceRepoId": repo_id or 0,
                    "targetRepoId": repo_id or 0,
                    "sourceRefId": source,
                    "targetRefId": target,
                },
            )
        except NotFoundError, ApiError:
            return [], "The repository's default reviewers could not be read, so none were added."
        users = found if isinstance(found, list) else []
        named = [
            (name, text(user, "slug"))
            for user in users
            if (name := text(user, "name") or text(user, "slug")) is not None
        ]
        return named, None

    async def create_pull_request(
        self,
        repository: str,
        source_branch: str,
        title: str,
        *,
        project: str | None = None,
        target_branch: str | None = None,
        description: str | None = None,
        reviewers: Sequence[str] = (),
        default_reviewers: bool = True,
        draft: bool = False,
    ) -> tuple[str, list[str], str | None, WriteOutcome]:
        """Open a pull request in one repository (blocked when dry-run is on).

        Both branches are checked first, in dry-run too. Without a target, a
        hotfix branch (by the branching model's prefix) goes to the model's
        production branch and any other to its development branch, else the
        repository's default branch. Bitbucket adds no default reviewers to a
        pull request made through the API, so they are looked up and added,
        leaving out the user, who cannot review their own pull request.

        Args:
            repository: Repository slug.
            source_branch: Branch with the changes.
            title: The pull request's title.
            project: Project key, or None for the default project.
            target_branch: Branch to merge into, or None to choose as above.
            description: Description in Markdown.
            reviewers: User names to ask, besides the default reviewers.
            default_reviewers: Add the repository's default reviewers.
            draft: Open it as a draft (Bitbucket 8.18 and later).

        Returns:
            The target branch's name, the reviewers asked, a note, and the outcome.

        Raises:
            AgentToolsError: If a branch is missing, both are the same, or a request fails.
        """
        key, slug = self._repo(project, repository)
        if not title.strip():
            raise AgentToolsError("The pull request needs a title.")
        source = await self._branch_ref(slug, key, source_branch, "source")
        notes: list[str] = []
        if target_branch and target_branch.strip():
            target = await self._branch_ref(slug, key, target_branch, "target")
        else:
            prefixes, development, production = await self.branch_model(slug, key)
            hotfix = prefixes.get("hotfix")
            name = source.removeprefix("refs/heads/")
            preferred = production if hotfix and name.startswith(hotfix) else development
            target = preferred or development or await self.default_branch(slug, key)
            notes.append(f"Target chosen from the repository's branches: {target}.")
        if target == source:
            raise AgentToolsError("The source and target branch are the same branch.")
        wanted: list[tuple[str, str | None]] = []
        if default_reviewers:
            found, note = await self._default_reviewers(key, slug, source, target)
            wanted.extend(found)
            if note:
                notes.append(note)
        wanted.extend((name.strip(), None) for name in reviewers if name.strip())
        me = (await self.user_slug(required=False) or "").casefold()
        asked = list(
            dict.fromkeys(
                name
                for name, user_slug in wanted
                if not me or me not in (name.casefold(), (user_slug or "").casefold())
            )
        )
        location: dict[str, JsonValue] = {"slug": slug, "project": {"key": key}}
        payload: dict[str, JsonValue] = {
            "title": title.strip(),
            "fromRef": {"id": source, "repository": dict(location)},
            "toRef": {"id": target, "repository": dict(location)},
            "reviewers": [{"user": {"name": name}} for name in asked],
        }
        if description is not None and description.strip():
            payload["description"] = description.strip()
        if draft:
            payload["draft"] = True
        outcome = await self._core.write(
            "POST", f"{self._api}/projects/{key}/repos/{slug}/pull-requests", payload
        )
        note = " ".join(notes) or None
        return target.removeprefix("refs/heads/"), asked, note, outcome

    async def get_file(
        self,
        repository: str,
        path: str,
        project: str | None = None,
        at: str | None = None,
        start_line: int = 1,
        max_lines: int = DEFAULT_FILE_LINES,
    ) -> FileContent:
        """Read lines of a file at a branch, tag or commit, numbered.

        Args:
            repository: Repository slug.
            path: Path of the file from the repository's root.
            project: Project key, or None for the default project.
            at: Branch, tag or commit; None for the default branch.
            start_line: First line to return, counted from 1.
            max_lines: How many lines, limited to 1,000.

        Returns:
            The lines, each as its number, a tab and its text.

        Raises:
            AgentToolsError: If the path is a folder or not text, or the request fails.
        """
        key, slug = self._repo(project, repository)
        wanted = path.strip().strip("/")
        if not wanted:
            raise AgentToolsError("The file path must not be empty.")
        if start_line < 1:
            raise AgentToolsError(f"{start_line} is not a valid line number.")
        limit = max(1, min(max_lines, MAX_FILE_LINES))
        params: dict[str, str | int] = {"start": start_line - 1, "limit": limit}
        revision = at.strip() if at is not None and at.strip() else None
        if revision is not None:
            params["at"] = revision
        try:
            body = as_object(
                await self._core.get(
                    f"{self._api}/projects/{key}/repos/{slug}/browse/{quote(wanted)}", params
                ),
                "file",
            )
        except NotFoundError as exc:
            where = f" at {revision}" if revision else ""
            raise AgentToolsError(f"{key}/{slug} has no file {wanted}{where}.") from exc
        if "children" in body:
            names = [
                text(item, "path", "toString") or ""
                for item in objects(value(body, "children", "values"))
            ]
            listed = ", ".join(n for n in names[:50] if n) or "nothing"
            raise AgentToolsError(f"{wanted} is a folder. It holds: {listed}.")
        if "lines" not in body:
            raise AgentToolsError(f"{wanted} is not a text file, so it has no lines to show.")
        lines = [text(item, "text") or "" for item in objects(body.get("lines"))]
        first = (number(body, "start") or 0) + 1
        numbered = "\n".join(f"{first + offset}\t{line}" for offset, line in enumerate(lines))
        return FileContent(
            path=wanted,
            at=revision,
            first_line=first,
            last_line=first + len(lines) - 1 if lines else 0,
            more_available=body.get("isLastPage") is False,
            content=numbered,
        )

    async def _changed_file(self, base: str, path: str) -> ChangedFile:
        """Find one of the files a pull request changes, by its new or old path.

        Args:
            base: API path of the pull request.
            path: The file's path as the caller gave it.

        Returns:
            The changed file.

        Raises:
            AgentToolsError: If the pull request does not change that file, or a
                request fails.
        """
        wanted = path.strip().strip("/")
        if not wanted:
            raise AgentToolsError("The file path must not be empty.")
        seen: list[str] = []
        start = 0
        more = True
        for _ in range(_CHANGES_PAGES):
            items, more = await self._page(
                f"{base}/changes", {"limit": MAX_RESULTS_LIMIT, "start": start}, "change list"
            )
            for item in items:
                after = text(item, "path", "toString") or ""
                before = text(item, "srcPath", "toString")
                if wanted in (after, before):
                    return ChangedFile(
                        path=after or wanted,
                        change=text(item, "type") or "UNKNOWN",
                        previous_path=before if before and before != after else None,
                    )
                if after:
                    seen.append(after)
            if not more or not items:
                break
            start += len(items)
        named = ", ".join(seen[:_LISTED_FILES])
        rest = len(seen) - _LISTED_FILES
        listing = f"{named} and {rest} more" if rest > 0 else named or "none"
        searched = " (searched the first 1,000)" if more else ""
        raise AgentToolsError(
            f"'{wanted}' is not one of the files this pull request changes{searched}. "
            f"Files it changes: {listing}."
        )

    async def comment_anchor(
        self,
        repository: str,
        pull_request_id: int,
        path: str,
        line: int | None = None,
        side: str = "new",
        project: str | None = None,
    ) -> CommentAnchor:
        """Work out where a comment on a file, or on one line of it, goes.

        The file must be one the pull request changes. For a line, the
        pull request's diff of that file is read to find whether the line was
        added, removed or left as context, which Bitbucket's anchor needs, and
        the diff's commit pair is kept so the comment stays on the diff it was
        made against. These are reads, so they happen in dry-run too.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            path: Path of the file, its new path if the pull request moves it.
            line: Line number in the file, or None for a comment on the whole file.
            side: new to count lines in the changed file, old in the file before.
            project: Project key, or None for the default project.

        Returns:
            The anchor and a description of the place.

        Raises:
            AgentToolsError: If a parameter is invalid, the line is not in the
                diff, or a request fails.
        """
        chosen = _choice(side, SIDES, "side")
        if line is not None and line < 1:
            raise AgentToolsError(f"{line} is not a valid line number.")
        base = self._pull_path(project, repository, pull_request_id)
        changed = await self._changed_file(base, path)
        anchor: dict[str, JsonValue] = {"path": changed.path, "diffType": "EFFECTIVE"}
        if changed.previous_path:
            anchor["srcPath"] = changed.previous_path
        if line is None:
            return CommentAnchor(anchor, f"{changed.path} (the whole file)")

        params: dict[str, str | int] = {"withComments": "false"}
        if changed.previous_path:
            params["srcPath"] = changed.previous_path
        body = as_object(
            await self._core.get(f"{base}/diff/{quote(changed.path)}", params=params), "diff"
        )
        diffs = objects(body.get("diffs")) if "diffs" in body else [body]
        file_type, line_key, changed_type, first_key = _SIDE[chosen]
        hunks: list[JsonObject] = []
        truncated = body.get("truncated") is True
        for diff in diffs:
            if diff.get("binary") is True:
                raise AgentToolsError(
                    f"{changed.path} is a binary file, so it has no lines to comment on. "
                    "Leave out line to comment on the whole file."
                )
            truncated = truncated or diff.get("truncated") is True
            hunks.extend(objects(diff.get("hunks")))
        for hunk in hunks:
            for segment in objects(hunk.get("segments")):
                kind = text(segment, "type")
                if kind not in (changed_type, "CONTEXT"):
                    continue
                for row in objects(segment.get("lines")):
                    if number(row, line_key) != line:
                        continue
                    anchor |= {"line": line, "lineType": kind, "fileType": file_type}
                    for key in ("fromHash", "toHash"):
                        if commit := text(body, key):
                            anchor[key] = commit
                    content = (text(row, "line") or "").strip()
                    shown = f": {content[:80]}" if content else ""
                    state = "unchanged" if kind == "CONTEXT" else kind.lower()
                    version = "new version" if chosen == "new" else "old version"
                    return CommentAnchor(
                        anchor, f"{changed.path} line {line} of the {version} ({state}{shown})"
                    )

        other = "old" if chosen == "new" else "new"
        cut = " The server cut the diff short, so later lines may be missing." if truncated else ""
        ranges = _ranges(hunks, first_key)
        if not ranges:
            raise AgentToolsError(
                f"The diff of {changed.path} has no lines on the {chosen} side "
                f"(change: {changed.change}). Use side={other}, or leave out line to comment "
                f"on the whole file.{cut}"
            )
        listed = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)
        raise AgentToolsError(
            f"Line {line} of {changed.path} is not in the pull request's diff. On the "
            f"{chosen} side the diff shows lines {listed}. Comment on one of those, use "
            f"side={other} for a removed line, or leave out line to comment on the whole "
            f"file.{cut}"
        )

    async def add_comment(
        self,
        repository: str,
        pull_request_id: int,
        comment: str,
        project: str | None = None,
        reply_to: int | None = None,
        task: bool = False,
        anchor: CommentAnchor | None = None,
        pending: bool = False,
    ) -> WriteOutcome:
        """Add a comment, reply or task to a pull request (blocked when dry-run is on).

        A pending comment is a draft of the user's review: only they see it
        until the review is submitted. A pending task is sent to ``comments``
        with severity ``BLOCKER``, as Bitbucket's documentation shows tasks,
        since ``blocker-comments`` documents no draft state.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            comment: Comment text in Markdown.
            project: Project key, or None for the default project.
            reply_to: Identifier of the comment to reply to, or None for a new thread.
            task: Post it as a task (a blocker comment) that must be resolved.
            anchor: Where in the diff it goes, from ``comment_anchor``; None for the
                pull request as a whole.
            pending: Add it as a draft of the user's review.

        Returns:
            The write outcome.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        if not comment.strip():
            raise AgentToolsError("Comment text must not be empty.")
        if reply_to is not None and reply_to < 1:
            raise AgentToolsError(f"{reply_to} is not a valid comment identifier.")
        if reply_to is not None and anchor is not None:
            raise AgentToolsError(
                "A reply goes in its comment's thread, wherever that is. Leave out the file "
                "and line, or leave out reply_to."
            )
        payload: dict[str, JsonValue] = {"text": comment}
        if reply_to is not None:
            payload["parent"] = {"id": reply_to}
        if anchor is not None:
            payload["anchor"] = dict(anchor.body)
        if pending:
            payload["state"] = "PENDING"
            if task:
                payload["severity"] = "BLOCKER"
            return await self._core.write("POST", f"{base}/comments", payload)
        return await self._core.write(
            "POST", f"{base}/{'blocker-comments' if task else 'comments'}", payload
        )

    async def _comment(self, base: str, comment_id: int) -> tuple[JsonObject, int]:
        """Fetch one comment of a pull request, with the version a change must name.

        Args:
            base: API path of the pull request.
            comment_id: The comment's identifier.

        Returns:
            The comment and its version.

        Raises:
            AgentToolsError: If the identifier is invalid, the comment does not
                exist, or Bitbucket gives no version.
        """
        if comment_id < 1:
            raise AgentToolsError(f"{comment_id} is not a valid comment identifier.")
        try:
            comment = as_object(await self._core.get(f"{base}/comments/{comment_id}"), "comment")
        except NotFoundError as exc:
            raise AgentToolsError(
                f"Comment {comment_id} is not on this pull request. Its comments' ids are in "
                "bitbucket_get_pull_request_activity."
            ) from exc
        version = number(comment, "version")
        if version is None:
            raise AgentToolsError(f"Bitbucket did not give comment {comment_id}'s version.")
        return comment, version

    async def update_comment(
        self,
        repository: str,
        pull_request_id: int,
        comment_id: int,
        project: str | None = None,
        comment: str | None = None,
        task: bool | None = None,
        resolved: bool | None = None,
    ) -> tuple[list[str], WriteOutcome]:
        """Edit a comment's text, turn it into a task or back, or resolve or reopen it.

        The comment is read first for its version, which Bitbucket requires so
        that a change made meanwhile is not overwritten; that read happens in
        dry-run too. Resolving a task sets its state; resolving a plain comment
        resolves its thread.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            comment_id: The comment's identifier.
            project: Project key, or None for the default project.
            comment: New text in Markdown, or None to keep it.
            task: True to make it a task, False a plain comment, None to keep it.
            resolved: True to resolve, False to reopen, None to leave it.

        Returns:
            What changes, in words, and the write outcome.

        Raises:
            AgentToolsError: If nothing would change, a parameter is invalid, or a
                request fails (only the author may change a comment's text).
        """
        base = self._pull_path(project, repository, pull_request_id)
        if comment is not None and not comment.strip():
            raise AgentToolsError("Comment text must not be empty.")
        if comment is None and task is None and resolved is None:
            raise AgentToolsError("Give new text, task, or resolved: nothing would change.")
        current, version = await self._comment(base, comment_id)
        payload: dict[str, JsonValue] = {"version": version}
        changes: list[str] = []
        if comment is not None:
            payload["text"] = comment
            changes.append("text edited")
        is_task = text(current, "severity") == "BLOCKER" if task is None else task
        if task is not None:
            payload["severity"] = "BLOCKER" if task else "NORMAL"
            changes.append("made a task" if task else "made a plain comment")
        if resolved is not None:
            if is_task:
                payload["state"] = "RESOLVED" if resolved else "OPEN"
                changes.append("task resolved" if resolved else "task reopened")
            else:
                payload["threadResolved"] = resolved
                changes.append("thread resolved" if resolved else "thread reopened")
        outcome = await self._core.write("PUT", f"{base}/comments/{comment_id}", payload)
        return changes, outcome

    async def delete_comment(
        self,
        repository: str,
        pull_request_id: int,
        comment_id: int,
        project: str | None = None,
    ) -> tuple[str, WriteOutcome]:
        """Delete a comment or task (blocked when dry-run is on).

        Bitbucket lets anyone delete their own comments, and refuses a comment
        that has replies. The comment is read first for its version.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            comment_id: The comment's identifier.
            project: Project key, or None for the default project.

        Returns:
            The start of the comment's text, and the write outcome.

        Raises:
            AgentToolsError: If the identifier is invalid or a request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        current, version = await self._comment(base, comment_id)
        words = " ".join((text(current, "text") or "").split())
        excerpt = words if len(words) <= 60 else f"{words[:57]}..."
        outcome = await self._core.write(
            "DELETE", f"{base}/comments/{comment_id}?version={version}", {}
        )
        return excerpt, outcome

    async def pending_review(
        self, repository: str, pull_request_id: int, project: str | None = None
    ) -> PendingReview:
        """List the user's draft comments on a pull request, its unsubmitted review.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.

        Returns:
            The drafts, replies included.

        Raises:
            AgentToolsError: If a parameter is invalid or the request fails.
        """
        base = self._pull_path(project, repository, pull_request_id)
        try:
            threads, more = await self._page(
                f"{base}/review", {"limit": MAX_RESULTS_LIMIT}, "pending review"
            )
        except NotFoundError as exc:
            raise AgentToolsError(
                "This Bitbucket has no draft reviews (pending comments came in 8.x)."
            ) from exc
        found: list[PendingComment] = []
        for thread in threads:
            _pending(thread, None, found, None)
        return PendingReview(returned=len(found), more_available=more, comments=found)

    async def submit_review(
        self,
        repository: str,
        pull_request_id: int,
        project: str | None = None,
        review: str = "comment",
        comment: str | None = None,
        reviewed_commit: str | None = None,
    ) -> tuple[int, WriteOutcome]:
        """Publish the user's draft comments, with an optional verdict and summary.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.
            review: comment (no verdict), approve or needs_work.
            comment: A general comment to publish with the review, or None.
            reviewed_commit: The commit the review was made on; Bitbucket refuses
                the review if the pull request has moved past it.

        Returns:
            How many drafts there were, and the write outcome.

        Raises:
            AgentToolsError: If there is nothing to submit, a parameter is
                invalid, or a request fails.
        """
        choice = _choice(re.sub(r"[\s-]+", "_", review.strip()), REVIEW_SUBMISSIONS, "review")
        if comment is not None and not comment.strip():
            comment = None
        commit = _commit(reviewed_commit) if reviewed_commit is not None else None
        drafts = await self.pending_review(repository, pull_request_id, project)
        if drafts.returned == 0 and choice == "comment" and comment is None:
            raise AgentToolsError(
                "Nothing to submit: there are no draft comments, no summary and no verdict. "
                "Add drafts with bitbucket_add_pull_request_comment and pending=true."
            )
        payload: dict[str, JsonValue] = {}
        if comment is not None:
            payload["commentText"] = comment
        if choice != "comment":
            payload["participantStatus"] = REVIEWS[choice]
        if commit is not None:
            payload["lastReviewedCommit"] = commit
        base = self._pull_path(project, repository, pull_request_id)
        outcome = await self._core.write("PUT", f"{base}/review", payload)
        return drafts.returned, outcome

    async def discard_review(
        self, repository: str, pull_request_id: int, project: str | None = None
    ) -> tuple[int, WriteOutcome]:
        """Delete all of the user's draft comments on a pull request.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            project: Project key, or None for the default project.

        Returns:
            How many drafts there were, and the write outcome.

        Raises:
            AgentToolsError: If there are no drafts or a request fails.
        """
        drafts = await self.pending_review(repository, pull_request_id, project)
        if drafts.returned == 0:
            raise AgentToolsError("There are no draft comments to discard.")
        base = self._pull_path(project, repository, pull_request_id)
        outcome = await self._core.write("DELETE", f"{base}/review", {})
        return drafts.returned, outcome

    async def set_review(
        self,
        repository: str,
        pull_request_id: int,
        review: str,
        project: str | None = None,
    ) -> tuple[str, WriteOutcome]:
        """Approve a pull request, mark it as needing work, or withdraw either.

        The user is looked up even in dry-run, so a missing slug is reported
        either way.

        Args:
            repository: Repository slug.
            pull_request_id: Pull request number within the repository.
            review: approve, needs_work or unapprove.
            project: Project key, or None for the default project.

        Returns:
            Bitbucket's name for the new status, and the write outcome.

        Raises:
            AgentToolsError: If a parameter is invalid, the user is unknown, or the
                request fails (for example on the user's own pull request).
        """
        choice = normalize_review(review)
        base = self._pull_path(project, repository, pull_request_id)
        slug = await self.user_slug()
        status = REVIEWS[choice]
        outcome = await self._core.write(
            "PUT", f"{base}/participants/{quote(slug or '', safe='')}", {"status": status}
        )
        return status, outcome

    async def issue_commits(
        self, issue_key: str, max_results: int | None = None
    ) -> tuple[list[IssueCommit], bool]:
        """List commits, in any repository, whose messages mention a Jira issue key.

        This uses Bitbucket's Jira integration, which needs the application
        link to Jira.

        Args:
            issue_key: Jira issue key, such as ABC-123.
            max_results: Row cap; defaults to the configured value, limited to 100.

        Returns:
            The commits, and whether the server has more.

        Raises:
            AgentToolsError: If the key is invalid, Bitbucket is not linked to Jira, or
                the request fails.
        """
        key = issue_key.strip().upper()
        if not _ISSUE_KEY.fullmatch(key):
            raise AgentToolsError(f"'{issue_key}' is not a valid issue key.")
        try:
            items, more = await self._page(
                f"{self._jira}/issues/{key}/commits",
                {"limit": self._limit(max_results), "maxChanges": 0},
                "issue commits",
            )
        except NotFoundError as exc:
            raise AgentToolsError(
                "Bitbucket could not list commits for a Jira issue. It is probably not "
                "linked to Jira."
            ) from exc
        commits = [
            IssueCommit(
                project=text(item, "repository", "project", "key") or "",
                repository=text(item, "repository", "slug") or "",
                id=text(item, "toCommit", "id") or "",
                short_id=text(item, "toCommit", "displayId"),
                author=text(item, "toCommit", "author", "displayName")
                or text(item, "toCommit", "author", "name"),
                authored=_timestamp(item.get("toCommit"), "authorTimestamp"),
                message=text(item, "toCommit", "message") or "",
            )
            for item in items
        ]
        return [c for c in commits if c.project and c.repository and c.id], more

    async def commit_pull_requests(
        self, project: str, repository: str, commit_id: str
    ) -> list[PullRequestSummary]:
        """List the pull requests in a repository that contain a commit.

        Args:
            project: Project key.
            repository: Repository slug.
            commit_id: Commit hash.

        Returns:
            The pull requests.

        Raises:
            AgentToolsError: If a part is invalid or the request fails.
        """
        key, slug = self._repo(project, repository)
        items, _ = await self._page(
            f"{self._api}/projects/{key}/repos/{slug}/commits/{_commit(commit_id)}/pull-requests",
            {"limit": MAX_RESULTS_LIMIT},
            "pull request list",
        )
        return [PullRequestSummary.model_validate(self._summary_fields(item)) for item in items]
