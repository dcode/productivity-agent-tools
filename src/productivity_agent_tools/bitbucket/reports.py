"""Build statuses and Code Insights reports: checking a caller's values and shaping requests.

These are what a CI server sends Bitbucket about a commit. Here they come from
an agent or a local script (the ``call`` CLI verb), so every value is checked
against the limits Bitbucket's 10.5 OpenAPI specification gives before anything
is sent, and forgiving spellings ("passed", "in progress") are accepted.
"""

import re
from collections.abc import Sequence

from pydantic import JsonValue

from productivity_agent_tools.bitbucket.models import InsightAnnotation, InsightData
from productivity_agent_tools.errors import AgentToolsError

BUILD_STATES: dict[str, str] = {
    "successful": "SUCCESSFUL",
    "success": "SUCCESSFUL",
    "succeeded": "SUCCESSFUL",
    "passed": "SUCCESSFUL",
    "pass": "SUCCESSFUL",
    "failed": "FAILED",
    "failure": "FAILED",
    "fail": "FAILED",
    "inprogress": "INPROGRESS",
    "running": "INPROGRESS",
    "started": "INPROGRESS",
    "cancelled": "CANCELLED",
    "canceled": "CANCELLED",
    "unknown": "UNKNOWN",
}
"""Accepted spellings, without spaces, dashes or underscores, and Bitbucket's state."""
INSIGHT_RESULTS: dict[str, str] = {
    "pass": "PASS",
    "passed": "PASS",
    "fail": "FAIL",
    "failed": "FAIL",
}
SEVERITIES: tuple[str, ...] = ("HIGH", "MEDIUM", "LOW")
ANNOTATION_TYPES: tuple[str, ...] = ("BUG", "CODE_SMELL", "VULNERABILITY")
MAX_ANNOTATIONS: int = 1000
"""Bitbucket's default cap per report; a request that would pass it is refused whole."""
MAX_DATA: int = 6
MAX_KEY: int = 255
MAX_URL: int = 450
MAX_TITLE: int = 450
MAX_DETAILS: int = 2000
MAX_MESSAGE: int = 2000
_FULL_COMMIT = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_REPORT_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SEPARATORS = re.compile(r"[\s_-]+")
_WEB = re.compile(r"^https?://\S+$")


def _words(value: str) -> str:
    """Fold a choice to lower case without spaces, dashes or underscores.

    Args:
        value: The caller's spelling.

    Returns:
        The folded value.
    """
    return _SEPARATORS.sub("", value.strip().lower())


def build_state(state: str) -> str:
    """Turn a caller's build state into Bitbucket's name for it.

    Args:
        state: Such as "successful", "failed", "in progress" or "passed".

    Returns:
        SUCCESSFUL, FAILED, INPROGRESS, CANCELLED or UNKNOWN.

    Raises:
        AgentToolsError: If the state is not one of them.
    """
    found = BUILD_STATES.get(_words(state))
    if found is None:
        raise AgentToolsError(
            f"'{state}' is not a build state. Use successful, failed, inprogress, cancelled "
            "or unknown."
        )
    return found


def full_commit(commit_id: str) -> str:
    """Require a full commit hash, which build statuses are stored under.

    Args:
        commit_id: The caller's hash.

    Returns:
        The hash in lower case.

    Raises:
        AgentToolsError: If it is abbreviated or not a hash.
    """
    cleaned = commit_id.strip()
    if not _FULL_COMMIT.fullmatch(cleaned):
        raise AgentToolsError(
            f"'{commit_id}' is not a full commit hash. Give all 40 characters (git rev-parse "
            "HEAD), or give pull_request_id to report on the pull request's latest commit."
        )
    return cleaned.lower()


def build_ref(ref: str | None) -> str | None:
    """Name the ref a build ran on in the form Bitbucket requires.

    Args:
        ref: A full ref (``refs/heads/main``), a branch name, or None.

    Returns:
        The full ref, a branch name being taken as ``refs/heads/...``, or None.

    Raises:
        AgentToolsError: If it is too long.
    """
    if ref is None or not ref.strip():
        return None
    cleaned = ref.strip()
    full = cleaned if cleaned.startswith("refs/") else f"refs/heads/{cleaned}"
    _limit(full, 1024, "ref")
    return full


def _limit(value: str, most: int, what: str) -> str:
    """Refuse a value longer than Bitbucket accepts.

    Args:
        value: The value.
        most: Longest accepted length.
        what: Its name, for the message.

    Returns:
        The value.

    Raises:
        AgentToolsError: If it is too long.
    """
    if len(value) > most:
        raise AgentToolsError(f"The {what} is {len(value)} characters; Bitbucket takes {most}.")
    return value


def _url(value: str | None, what: str) -> str | None:
    """Check an optional web address.

    Args:
        value: The address, or None.
        what: Its name, for the message.

    Returns:
        The address, or None.

    Raises:
        AgentToolsError: If it is not an http or https address, or too long.
    """
    if value is None or not value.strip():
        return None
    cleaned = value.strip()
    if not _WEB.fullmatch(cleaned):
        raise AgentToolsError(f"The {what} must be an http or https address.")
    return _limit(cleaned, MAX_URL, what)


def report_key(key: str) -> str:
    """Check the key that names a build or a report on a commit.

    Args:
        key: Such as ``local-ci`` or ``com.example.lint``.

    Returns:
        The key.

    Raises:
        AgentToolsError: If it is empty, too long, or has characters a URL path would mangle.
    """
    cleaned = key.strip()
    if not _REPORT_KEY.fullmatch(cleaned):
        raise AgentToolsError(
            f"'{key}' is not a usable key: use letters, digits, dots, dashes and underscores."
        )
    return _limit(cleaned, MAX_KEY, "key")


def build_payload(
    *,
    key: str,
    state: str,
    url: str,
    name: str | None = None,
    description: str | None = None,
    duration_seconds: float | None = None,
    build_number: str | None = None,
    ref: str | None = None,
    tests: tuple[int | None, int | None, int | None] = (None, None, None),
) -> dict[str, JsonValue]:
    """Build the body of ``POST .../commits/{hash}/builds``.

    Args:
        key: The build's key; a later report with the same key replaces it.
        state: Bitbucket's state name, from ``build_state``.
        url: Where to read the build's results.
        name: A display name, or None to show the key.
        description: A line describing the run.
        duration_seconds: How long it took.
        build_number: The run's number or name.
        ref: The full ref it ran on.
        tests: Passed, failed and skipped test counts; None where unknown.

    Returns:
        The request body.

    Raises:
        AgentToolsError: If a value is out of Bitbucket's limits.
    """
    payload: dict[str, JsonValue] = {"key": report_key(key), "state": state}
    payload["url"] = _url(url, "build URL") or ""
    if name is not None and name.strip():
        payload["name"] = _limit(name.strip(), MAX_KEY, "name")
    if description is not None and description.strip():
        payload["description"] = description.strip()
    if duration_seconds is not None:
        if duration_seconds < 0:
            raise AgentToolsError("The duration must not be negative.")
        payload["duration"] = round(duration_seconds * 1000)
    if build_number is not None and build_number.strip():
        payload["buildNumber"] = _limit(build_number.strip(), MAX_KEY, "build number")
    if ref is not None:
        payload["ref"] = ref
    if any(count is not None for count in tests):
        if any(count is not None and count < 0 for count in tests):
            raise AgentToolsError("Test counts must not be negative.")
        passed, failed, skipped = (count or 0 for count in tests)
        payload["testResults"] = {"successful": passed, "failed": failed, "skipped": skipped}
    return payload


def insight_result(result: str | None) -> str | None:
    """Turn a caller's report result into PASS or FAIL.

    Args:
        result: pass, fail, or None for a report with no verdict.

    Returns:
        PASS, FAIL or None.

    Raises:
        AgentToolsError: If it is something else.
    """
    if result is None or not result.strip():
        return None
    found = INSIGHT_RESULTS.get(_words(result))
    if found is None:
        raise AgentToolsError(f"'{result}' is not a report result. Use pass or fail.")
    return found


def _data(item: InsightData) -> dict[str, JsonValue]:
    """Shape one of a report's data fields, typed from its value.

    Args:
        item: Title and value.

    Returns:
        The field as Bitbucket takes it.
    """
    kind = (
        "BOOLEAN"
        if isinstance(item.value, bool)
        else "NUMBER"
        if isinstance(item.value, int | float)
        else "TEXT"
    )
    return {"title": item.title, "type": kind, "value": item.value}


def report_payload(
    *,
    title: str,
    result: str | None,
    details: str | None,
    reporter: str | None,
    link: str | None,
    data: Sequence[InsightData],
) -> dict[str, JsonValue]:
    """Build the body of ``PUT .../reports/{key}``.

    Args:
        title: The report's name.
        result: PASS, FAIL or None.
        details: What the report is about; newlines are kept.
        reporter: The tool that made it.
        link: Where its full results are.
        data: Up to six labelled values shown on the report.

    Returns:
        The request body.

    Raises:
        AgentToolsError: If a value is out of Bitbucket's limits.
    """
    if not title.strip():
        raise AgentToolsError("The report needs a title.")
    if len(data) > MAX_DATA:
        raise AgentToolsError(f"A report shows at most {MAX_DATA} data fields; {len(data)} given.")
    payload: dict[str, JsonValue] = {
        "title": _limit(title.strip(), MAX_TITLE, "title"),
        "data": [_data(item) for item in data],
    }
    if result is not None:
        payload["result"] = result
    if details is not None and details.strip():
        payload["details"] = _limit(details.strip(), MAX_DETAILS, "details")
    if reporter is not None and reporter.strip():
        payload["reporter"] = _limit(reporter.strip(), MAX_TITLE, "reporter")
    if (address := _url(link, "report link")) is not None:
        payload["link"] = address
    return payload


def annotations_payload(
    annotations: Sequence[InsightAnnotation],
) -> tuple[list[JsonValue], int]:
    """Shape a report's annotations, most severe first, within Bitbucket's cap.

    Args:
        annotations: Findings, each on a file and line or on the commit as a whole.

    Returns:
        The annotations to send, and how many were left out over the cap.

    Raises:
        AgentToolsError: If a severity, type or link is invalid.
    """
    shaped: list[tuple[int, dict[str, JsonValue]]] = []
    for item in annotations:
        severity = item.severity.strip().upper()
        if severity not in SEVERITIES:
            raise AgentToolsError(f"'{item.severity}' is not a severity. Use high, medium or low.")
        message = " ".join(item.message.split()) or "(no message)"
        if len(message) > MAX_MESSAGE:
            message = f"{message[: MAX_MESSAGE - 3]}..."
        body: dict[str, JsonValue] = {"message": message, "severity": severity}
        if item.path is not None and item.path.strip():
            body["path"] = item.path.strip().strip("/")
        if item.line is not None and item.line > 0:
            body["line"] = item.line
        if item.type is not None and item.type.strip():
            kind = _SEPARATORS.sub("_", item.type.strip().upper())
            if kind not in ANNOTATION_TYPES:
                raise AgentToolsError(
                    f"'{item.type}' is not an annotation type. Use bug, code_smell or "
                    "vulnerability."
                )
            body["type"] = kind
        if (address := _url(item.link, "annotation link")) is not None:
            body["link"] = address
        shaped.append((SEVERITIES.index(severity), body))
    shaped.sort(key=lambda pair: pair[0])
    kept: list[JsonValue] = [body for _, body in shaped[:MAX_ANNOTATIONS]]
    return kept, max(0, len(shaped) - MAX_ANNOTATIONS)
