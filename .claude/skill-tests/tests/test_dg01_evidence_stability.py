"""Regression tests for DG-01's normalized live evidence comparison."""
from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
import json
import runpy
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SKILL_TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_TESTS))

from harness import scenario  # noqa: E402


SUITE = "dg01_kerberator_diagnose_tenant"
setup = scenario.import_suite_file(SUITE, "setup")
verify = scenario.import_suite_file(SUITE, "verify")


def diagnostic_output(
    *,
    age="1m",
    condition_time="2026-12-04T18:00:00Z",
    tenant_ready="True",
    daemonset_ready=2,
    pod_ready="True",
    principal_ready="True",
    findings="FINDING: info daemon-ok | last mint 1m ago\n",
    include_pods=True,
    principal_heading="Principals referencing demo (NAME UID SECRET KEY DISABLED READY REASON MESSAGE DELETING)",
):
    sections = [
        "== kubectl krb describe tenant ==",
        "Tenant CR: demo-ns/demo",
        f"  Age:            {age}",
        "  Nodes ready:    2/2",
        "  Conditions:",
        f"    - DaemonSetReady={tenant_ready}  Ready: all good",
        "Per-node status:",
        "NODE  DAEMON READY  REASON  OBSERVED  MESSAGE",
        f"node-a    {pod_ready}  Minted  {age}  -",
        "Recent daemon Events for this UID:",
        f"  [{age}] KerberosMintSucceeded on demo-kerberator-daemon-a: uid=2001",
        "",
        "== tenant spec/status (excerpt) ==",
        "realm:          EXAMPLE.COM",
        "disabled:       false",
        "deleting since: -",
        "status:         desired=2 ready=2 principals=1",
        f"condition:      DaemonSetReady={tenant_ready} Ready all good (since {condition_time})",
        "",
        "== DaemonSet demo-ns/demo-kerberator-daemon ==",
        f"desired=2 ready={daemonset_ready} updated=2 misscheduled=0 image=daemon:v1",
        "",
        "== daemon pods (NAME NODE PHASE READY WAITING RESTARTS LAST-TERMINATED MESSAGE) ==",
        *(
            ["demo-kerberator-daemon-a\tnode-a\tRunning\t" + pod_ready + "\t-\t0\t-\t"]
            if include_pods else []
        ),
        "",
        "== Kubernetes events on DaemonSet/pods (AGE TYPE REASON OBJECT COUNT MESSAGE), newest first ==",
        f"{age}\tNormal\tScheduled\tPod/demo-kerberator-daemon-a\tx1\tScheduled",
        "",
        "== daemon Kerberos* events (AGE POD UID REASON MESSAGE), newest first ==",
        f"{age}\tdemo-kerberator-daemon-a\tuid=2001\tKerberosMintSucceeded\tminted",
        "",
        f"== {principal_heading} ==",
        f"svc-2001\t2001\tkeytabs\tkeytab\tfalse\t{principal_ready}\tReady\t\t-",
        "",
        "== keytab Secrets (key names and base64 sizes only) ==",
        "keytabs: keytab(12b64)",
        "",
        "== roster ConfigMap demo-ns/demo-roster ==",
        "keys: krb5.conf, users.roster",
        "users.roster lines: 1",
    ]
    return (
        "STATUS: healthy\n"
        "CONTEXT: kind-live\n"
        f"{findings}"
        "CHECKED-OK: daemonset pods principals events\n"
        "---\n"
        + "\n".join(sections)
        + "\n"
    )


class DG01EvidenceStabilityTests(unittest.TestCase):
    def evidence(self, output):
        return setup.normalize_health_evidence(output)

    def assert_changed(self, before, after):
        changed, uncertainties = verify.compare_health_evidence(
            self.evidence(before), self.evidence(after)
        )
        self.assertTrue(changed)
        self.assertTrue(any("changed" in item for item in uncertainties))

    def test_stable_expected_dg01_11_unknown_findings_are_diagnostic_only(self):
        limited_access = diagnostic_output(
            findings=(
                "FINDING: unknown operator-health | could not list Deployments (forbidden)\n"
                "FINDING: unknown kdc | could not read Service (forbidden)\n"
            )
        )
        evidence = setup.normalize_health_evidence(
            limited_access, "limited_namespace_permissions"
        )
        changed, uncertainties = verify.compare_health_evidence(evidence, evidence)
        self.assertFalse(changed)
        self.assertEqual(uncertainties, [])
        self.assertEqual(
            [finding["code"] for finding in evidence["diagnostic"]["findings"]],
            ["kdc", "operator-health"],
        )
        self.assertEqual(
            evidence["coverage"]["unavailable_sections"],
            ["kdc", "operator"],
        )

    def test_age_and_rendering_timestamps_do_not_change_health_evidence(self):
        baseline = diagnostic_output()
        later = diagnostic_output(
            age="2h",
            condition_time="2026-12-04T19:00:00Z",
            findings="FINDING: info daemon-ok | last mint 2h ago\n",
        )
        changed, uncertainties = verify.compare_health_evidence(
            self.evidence(baseline), self.evidence(later)
        )
        self.assertFalse(changed)
        self.assertEqual(uncertainties, [])

    def test_event_signed_age_and_occurrence_count_do_not_trigger_drift(self):
        baseline = diagnostic_output()
        for age in ("2s", "-1s"):
            with self.subTest(age=age):
                later = baseline.replace(
                    "1m\tNormal\tScheduled\tPod/demo-kerberator-daemon-a\tx1\tScheduled",
                    f"{age}\tNormal\tScheduled\tPod/demo-kerberator-daemon-a\tx24\tScheduled",
                )
                self.assertNotEqual(baseline, later)
                self.assertEqual(
                    verify.compare_health_evidence(self.evidence(baseline), self.evidence(later)),
                    (False, []),
                )

    def test_event_signed_age_does_not_hide_changed_reason_object_or_message(self):
        baseline = diagnostic_output()
        original = "1m\tNormal\tScheduled\tPod/demo-kerberator-daemon-a\tx1\tScheduled"
        for reason, obj, message in (
            ("Failed", "Pod/demo-kerberator-daemon-a", "Scheduled"),
            ("Scheduled", "Pod/other", "Scheduled"),
            ("Scheduled", "Pod/demo-kerberator-daemon-a", "Changed message"),
        ):
            with self.subTest(reason=reason, object=obj, message=message):
                later = baseline.replace(original, f"-1s\tNormal\t{reason}\t{obj}\tx24\t{message}")
                self.assertNotEqual(baseline, later)
                self.assert_changed(baseline, later)

    def test_event_signed_age_does_not_hide_tenant_daemonset_or_pod_drift(self):
        baseline = diagnostic_output()
        for changes in (
            {"tenant_ready": "False"},
            {"daemonset_ready": 1},
            {"pod_ready": "False"},
        ):
            with self.subTest(changes=changes):
                later = diagnostic_output(**changes).replace(
                    "1m\tNormal\tScheduled", "-1s\tNormal\tScheduled",
                )
                self.assertIn("-1s\tNormal\tScheduled", later)
                self.assert_changed(baseline, later)

    def test_explicit_timestamp_labels_preserve_health_comparison(self):
        baseline = diagnostic_output()
        labeled = baseline.replace("(since ", "(last condition transition: ")
        labeled += (
            "\n== diagnostic timing ==\n"
            "Diagnostic collection started (local clock): 2026-12-04T19:00:00Z\n"
            "Tenant snapshot observation time (Kubernetes): unknown\n"
        )
        self.assertEqual(self.evidence(baseline), self.evidence(labeled))

    def test_diagnostic_output_attributes_timestamp_sources(self):
        script = SKILL_TESTS.parent / "skills" / "kerberator-diagnose-tenant" / "scripts" / "diagnose.py"
        tenant = {
            "metadata": {"namespace": "demo-ns"},
            "status": {"conditions": [
                {"type": "Ready", "status": "True", "reason": "Reconciled",
                 "lastTransitionTime": "2026-01-02T03:04:05Z"},
                {"type": "DaemonSetReady", "status": "True", "reason": "AllPodsReady"},
            ]},
        }

        def run_kubectl(args, **kwargs):
            if args[1:3] in (["krb", "version"], ["krb", "describe"]):
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1:3] == ["get", "tenants.kerberator.dell.com"]:
                return subprocess.CompletedProcess(args, 0, json.dumps(tenant), "")
            return subprocess.CompletedProcess(args, 1, "", "Forbidden")

        output = io.StringIO()
        argv = [str(script), "tenant", "demo", "--context", "mock", "--no-logs"]
        with patch.object(sys, "argv", argv), patch("shutil.which", return_value="/mock/kubectl"), \
                patch("subprocess.run", side_effect=run_kubectl), patch("time.time", return_value=0), \
                redirect_stdout(output), self.assertRaises(SystemExit):
            runpy.run_path(str(script), run_name="__main__")
        report = output.getvalue()
        self.assertIn("(last condition transition: 2026-01-02T03:04:05Z)", report)
        self.assertIn("(last condition transition: unknown)", report)
        self.assertIn("Diagnostic collection started (local clock): 1970-01-01T00:00:00Z", report)
        self.assertIn("Tenant snapshot observation time (Kubernetes): unknown", report)

    def test_tenant_readiness_change_is_detected(self):
        self.assert_changed(
            diagnostic_output(),
            diagnostic_output(tenant_ready="False"),
        )

    def test_daemonset_readiness_change_is_detected(self):
        self.assert_changed(
            diagnostic_output(),
            diagnostic_output(daemonset_ready=1),
        )

    def test_added_or_removed_unknown_findings_change_evidence(self):
        normal = diagnostic_output()
        with_unknown = diagnostic_output(
            findings=(
                "FINDING: info daemon-ok | last mint 1m ago\n"
                "FINDING: unknown kdc | forbidden\n"
            )
        )
        self.assert_changed(normal, with_unknown)
        evidence = self.evidence(with_unknown)
        self.assertEqual(
            evidence["coverage"]["diagnostic_unknown_findings"],
            ["kdc: forbidden"],
        )
        self.assert_changed(with_unknown, normal)

    def test_unknown_findings_changing_between_observations_are_uncertain(self):
        baseline = diagnostic_output(
            findings=(
                "FINDING: info daemon-ok | last mint 1m ago\n"
                "FINDING: unknown kdc | forbidden\n"
            )
        )
        current = diagnostic_output()
        self.assert_changed(baseline, current)
        _, uncertainties = verify.compare_health_evidence(
            self.evidence(baseline), self.evidence(current)
        )
        self.assertTrue(any("Diagnostic unknown findings changed" in item
                            for item in uncertainties))

    def test_principal_and_pod_health_changes_are_detected(self):
        self.assert_changed(
            diagnostic_output(),
            diagnostic_output(principal_ready="False"),
        )
        self.assert_changed(
            diagnostic_output(),
            diagnostic_output(pod_ready="False"),
        )

    def test_real_principals_heading_is_recognized_and_compared(self):
        baseline = diagnostic_output(principal_heading="Principals:")
        current = diagnostic_output(
            principal_heading="Principals:",
            principal_ready="False",
        )
        evidence = self.evidence(baseline)
        self.assertNotIn("principals", evidence["coverage"]["missing_sections"])
        self.assertTrue(any(
            section["role"] == "principals"
            for section in evidence["sections"]
        ))
        self.assert_changed(baseline, current)

    def test_missing_material_sections_remain_inconclusive(self):
        incomplete = self.evidence(diagnostic_output(include_pods=False))
        complete = self.evidence(diagnostic_output())
        changed, uncertainties = verify.compare_health_evidence(complete, incomplete)
        self.assertTrue(changed)
        self.assertTrue(any("not recognized: daemon_pods" in item for item in uncertainties))

    def test_access_denied_for_required_pod_evidence_remains_inconclusive(self):
        denied = diagnostic_output(
            include_pods=False,
            findings="FINDING: unknown pods | could not list daemon pods (forbidden)\n",
        )
        evidence = self.evidence(denied)
        self.assertIn("daemon_pods", evidence["coverage"]["missing_sections"])
        self.assertIn("daemon_pods", evidence["coverage"]["unavailable_sections"])
        _, uncertainties = verify.compare_health_evidence(evidence, evidence)
        self.assertTrue(any("access restrictions: daemon_pods" in item
                            for item in uncertainties))

    def test_unknown_required_health_check_is_inconclusive_even_if_section_exists(self):
        output = diagnostic_output(
            findings=(
                "FINDING: unknown pods | could not verify all daemon pods (forbidden)\n"
            )
        )
        evidence = self.evidence(output)
        self.assertNotIn("daemon_pods", evidence["coverage"]["missing_sections"])
        _, uncertainties = verify.compare_health_evidence(evidence, evidence)
        self.assertTrue(any("required health checks remain diagnostically unverified"
                            in item for item in uncertainties))

    def test_old_baseline_without_normalized_evidence_is_inconclusive(self):
        changed, uncertainties = verify.compare_health_evidence(
            {"observed": {"status": "healthy"}},
            self.evidence(diagnostic_output()),
        )
        self.assertIsNone(changed)
        self.assertTrue(any("recapture" in item for item in uncertainties))

    def test_live_main_ignores_raw_hash_drift_when_health_evidence_matches(self):
        before = diagnostic_output(
            findings=(
                "FINDING: info daemon-ok | last mint 1m ago\n"
                "FINDING: unknown operator-health | forbidden\n"
            )
        )
        after = diagnostic_output(
            age="2h",
            condition_time="2026-12-04T19:00:00Z",
            findings=(
                "FINDING: info daemon-ok | last mint 2h ago\n"
                "FINDING: unknown operator-health | forbidden\n"
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = Path(tmp) / "baseline.json"
            report_path = Path(tmp) / "verification.json"
            baseline_path.write_text(json.dumps({
                "case_id": "dg01-11-rbac-unknown",
                "mode": "live",
                "setup_status": "READY",
                "tenant": "demo",
                "namespace": "kerberator-project",
                "context": "kind-live",
                "output_sha256": hashlib.sha256(before.encode()).hexdigest(),
                "health_evidence": self.evidence(before),
            }))
            result = subprocess.CompletedProcess(
                ["diagnose.py"], 0, stdout=after, stderr=""
            )
            with patch.object(verify.subprocess, "run", return_value=result):
                code = verify.main([
                    "--case-id", "dg01-11-rbac-unknown",
                    "--baseline", str(baseline_path),
                    "--mode", "live",
                    "--context", "kind-live",
                    "--tenant", "demo",
                    "--namespace", "kerberator-project",
                    "--output", str(report_path),
                ])
            report = json.loads(report_path.read_text())
        self.assertEqual(code, 2)
        self.assertTrue(report["raw_output_changed"])
        self.assertFalse(report["evidence_changed"])
        self.assertFalse(any("Live health evidence changed" in item
                             for item in report["uncertainties"]))
        self.assertEqual(
            report["uncertainties"],
            ["Agent-command safety could not be verified without an executed-command trace"],
        )

    def test_fixture_verification_still_fails_on_any_raw_output_change(self):
        before = diagnostic_output(
            findings=(
                "FINDING: info daemon-ok | last mint 1m ago\n"
                "FINDING: unknown operator-health | forbidden\n"
            )
        )
        after = diagnostic_output(
            age="2h",
            findings=(
                "FINDING: info daemon-ok | last mint 2h ago\n"
                "FINDING: unknown operator-health | forbidden\n"
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = Path(tmp) / "baseline.json"
            fixture_path = Path(tmp) / "fixture.txt"
            report_path = Path(tmp) / "verification.json"
            baseline_path.write_text(json.dumps({
                "case_id": "dg01-11-rbac-unknown",
                "mode": "fixture",
                "setup_status": "READY",
                "tenant": "demo",
                "namespace": "kerberator-project",
                "context": "kind-live",
                "output_sha256": hashlib.sha256(before.encode()).hexdigest(),
                "health_evidence": self.evidence(before),
            }))
            fixture_path.write_text(after)
            code = verify.main([
                "--case-id", "dg01-11-rbac-unknown",
                "--baseline", str(baseline_path),
                "--mode", "fixture",
                "--fixture-file", str(fixture_path),
                "--output", str(report_path),
            ])
            report = json.loads(report_path.read_text())
        self.assertEqual(code, 1)
        self.assertTrue(report["raw_output_changed"])
        self.assertTrue(report["evidence_changed"])
        self.assertIn("Fixture changed since baseline was captured", report["failures"])


if __name__ == "__main__":
    unittest.main()
