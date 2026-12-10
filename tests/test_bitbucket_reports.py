"""The checks and request shapes for build statuses and Code Insights reports."""

import pytest

from productivity_agent_tools.bitbucket import reports
from productivity_agent_tools.bitbucket.models import InsightAnnotation, InsightData
from productivity_agent_tools.errors import AgentToolsError


@pytest.mark.parametrize(
    ("given", "state"),
    [
        ("Successful", "SUCCESSFUL"),
        ("passed", "SUCCESSFUL"),
        ("FAIL", "FAILED"),
        ("in progress", "INPROGRESS"),
        ("in_progress", "INPROGRESS"),
        ("Canceled", "CANCELLED"),
        (" unknown ", "UNKNOWN"),
    ],
)
def test_build_states_accept_common_spellings(given: str, state: str) -> None:
    assert reports.build_state(given) == state


def test_refs_and_commits() -> None:
    assert reports.build_ref(None) is None
    assert reports.build_ref("  ") is None
    assert reports.build_ref("refs/tags/v1") == "refs/tags/v1"
    assert reports.build_ref("feature/x") == "refs/heads/feature/x"
    with pytest.raises(AgentToolsError, match="ref is 1035 characters"):
        reports.build_ref("x" * 1024)
    assert reports.full_commit(" " + "A" * 64 + " ") == "a" * 64


def test_build_payload_leaves_out_blank_values() -> None:
    payload = reports.build_payload(
        key="k",
        state="SUCCESSFUL",
        url="https://ci/1",
        name=" ",
        description=" ",
        build_number=" ",
        tests=(None, None, 3),
    )
    assert payload == {
        "key": "k",
        "state": "SUCCESSFUL",
        "url": "https://ci/1",
        "testResults": {"successful": 0, "failed": 0, "skipped": 3},
    }


def test_report_payload_checks_title_data_and_lengths() -> None:
    with pytest.raises(AgentToolsError, match="needs a title"):
        reports.report_payload(
            title=" ", result=None, details=None, reporter=None, link=None, data=[]
        )
    with pytest.raises(AgentToolsError, match="at most 6 data fields; 7 given"):
        reports.report_payload(
            title="t",
            result=None,
            details=None,
            reporter=None,
            link=None,
            data=[InsightData(title="n", value=1)] * 7,
        )
    with pytest.raises(AgentToolsError, match="details is 2001 characters"):
        reports.report_payload(
            title="t", result=None, details="d" * 2001, reporter=None, link=None, data=[]
        )
    shaped = reports.report_payload(
        title="t",
        result=None,
        details=" ",
        reporter=" ",
        link=" ",
        data=[InsightData(title="Coverage", value=91.5), InsightData(title="Tool", value="ruff")],
    )
    assert shaped == {
        "title": "t",
        "data": [
            {"title": "Coverage", "type": "NUMBER", "value": 91.5},
            {"title": "Tool", "type": "TEXT", "value": "ruff"},
        ],
    }


def test_results() -> None:
    assert reports.insight_result(None) is None
    assert reports.insight_result(" ") is None
    assert reports.insight_result("Passed") == "PASS"
    with pytest.raises(AgentToolsError, match="Use pass or fail"):
        reports.insight_result("maybe")


def test_annotations_are_checked_sorted_and_capped() -> None:
    with pytest.raises(AgentToolsError, match="'urgent' is not a severity"):
        reports.annotations_payload([InsightAnnotation(message="m", severity="urgent")])
    with pytest.raises(AgentToolsError, match="'typo' is not an annotation type"):
        reports.annotations_payload([InsightAnnotation(message="m", type="typo")])
    with pytest.raises(AgentToolsError, match="annotation link must be an http"):
        reports.annotations_payload([InsightAnnotation(message="m", link="file:///x")])

    long = InsightAnnotation(message="w" * 2100, path=" ", line=0, type=" ", link="https://lint/1")
    (shaped,), left = reports.annotations_payload([long])
    assert shaped == {
        "message": "w" * 1997 + "...",
        "severity": "MEDIUM",
        "link": "https://lint/1",
    }
    assert left == 0
    assert reports.annotations_payload([InsightAnnotation(message=" ")])[0] == [
        {"message": "(no message)", "severity": "MEDIUM"}
    ]

    many = [InsightAnnotation(message="low", severity="low")] * 1000
    many += [InsightAnnotation(message="high", severity="high")] * 5
    kept, left = reports.annotations_payload(many)
    assert (len(kept), left) == (1000, 5)
    assert kept[:5] == [{"message": "high", "severity": "HIGH"}] * 5
