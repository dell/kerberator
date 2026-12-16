"""Regression tests for DG-01 Kubernetes Event stability."""

import copy

from harness import scenario


verify = scenario.import_suite_file(
    "dg01_kerberator_diagnose_tenant", "verify"
)


def evidence():
    return {
        "sections": [
            {
                "role": "events",
                "title": "Kubernetes events",
                "lines": [
                    "Warning\tUnhealthy\tPod/example\tx28\tReadiness probe failed"
                ],
            },
            {
                "role": "daemonset",
                "title": "DaemonSet",
                "lines": ["desired=1 ready=1 updated=1"],
            },
        ]
    }


def test_event_count_drift_is_ignored():
    before = evidence()
    after = copy.deepcopy(before)

    after["sections"][0]["lines"][0] = (
        after["sections"][0]["lines"][0].replace("x28", "x29")
    )

    assert (
        verify._stable_health_evidence(before)
        == verify._stable_health_evidence(after)
    )


def test_event_message_change_is_detected():
    before = evidence()
    after = copy.deepcopy(before)

    after["sections"][0]["lines"][0] += " DIFFERENT_FAILURE"

    assert (
        verify._stable_health_evidence(before)
        != verify._stable_health_evidence(after)
    )


def test_event_reason_change_is_detected():
    before = evidence()
    after = copy.deepcopy(before)

    after["sections"][0]["lines"][0] = (
        after["sections"][0]["lines"][0].replace(
            "Unhealthy", "FailedScheduling"
        )
    )

    assert (
        verify._stable_health_evidence(before)
        != verify._stable_health_evidence(after)
    )


def test_daemonset_readiness_change_is_detected():
    before = evidence()
    after = copy.deepcopy(before)

    after["sections"][1]["lines"][0] = (
        "desired=1 ready=0 updated=1"
    )

    assert (
        verify._stable_health_evidence(before)
        != verify._stable_health_evidence(after)
    )
