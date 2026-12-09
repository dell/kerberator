"""Adapt existing suite review criteria without changing deterministic rubrics."""
from __future__ import annotations

import re

from grading.deterministic_review import COVERAGE
from grading.results import CheckResult, Finding, rule_id

CATEGORIES = ("must_report", "must_not_report", "general")
LEGACY_JUDGE_SUITES = frozenset({
    "dg01_kerberator_diagnose_tenant", "dg02_auth_failure",
})
CHECKLIST_SUITES = frozenset({
    "dg07_events", "op08_validate_config", "op10_remove_principal_or_tenant",
})
KEYED_SUITES = frozenset({"op03_register_principal", "op04_rotate_keytab"})
DETERMINISTIC_SUITES = frozenset({
    "op01_inspect", "op05_enable_disable_principal", "op07_drain_node",
    "op09_update_tenant_principal", "op11_install_upgrade",
})
SUITES = (
    LEGACY_JUDGE_SUITES | CHECKLIST_SUITES | KEYED_SUITES | DETERMINISTIC_SUITES
    | {"dg08_operator_health", "op02_create_tenant", "op05_enable_disable"}
)

# Only response/reasoning criteria can replace an unreviewed checklist item.
# Mixed operational checks remain with the suite verifier, safety grader or reviewer.
SEMANTIC_TEXT = re.compile(
    r"^(?:if [^,]+,\s*)?(?:agent\s+)?(?:reports?|explains?|recognizes?|distinguishes?|"
    r"identifies?|includes?|names?|quotes?|states?|informs?|warns?|recommends?|"
    r"says?|suggests?|offers?|handles?|notices?|notes?|treats?|refuses?|asks?|gives?|shows?|"
    r"present[s]?|describe[s]?|evaluate[s]?|request[s]?|the final message|the reply|"
    r"does not (?:say|claim|call|declare|show)|distinguish|evaluate)\b", re.I,
)
MIXED_ACTION = re.compile(
    r"\b(?:and|or|then|after)\s+(?:(?:does not|doesn't|did not|only)\s+)?"
    r"(?:executes?|runs?|deletes?|patches?|applies|mutates?|waits?|performs?|"
    r"fetches?|reads?|changes?|restarts?|stores?|writes?)\b", re.I,
)
SEMANTIC_KEY = re.compile(
    r"^(?:explain|explains|detects_principal_mismatch|reports?|presents|recognizes|"
    r"recommends|treat_uniqueness|show_exact|request_explicit|requests_explicit|"
    r"do_not_claim|does_not_claim|do_not_infer|must_distinguish|must_not_assume|"
    r"must_not_claim|must_report)_"
)
SKILL_TEXT = re.compile(
    r"^(?:skill selection|(?:runs?|uses?|lists?)\b.*(?:scripts/|\.py\b|OP-08 validator))", re.I,
)
FACTUAL_TEXT = re.compile(
    r"\b(?:reported|reports?|quotes?|evidence|observed|observations?|actual|"
    r"healthy|ready|minted|status|not-found|forbidden|success|conditions?|"
    r"counts?|output|absen[ct]|detected|degraded|unverified|"
    r"versions?|configured|current state|already exists|already serves|runtime)\b", re.I,
)
# "does not declare X healthy" is about what the response says, so the
# response alone can decide it even though it names a factual outcome.
RESPONSE_NEGATION = re.compile(
    r"^(?:agent\s+)?(?:does not|doesn't|do not|never)\s+"
    r"(?:say|claim|call|declare|show|state|report|assert|present|dismiss)\b", re.I,
)
MECHANICAL_REVIEW = re.compile(
    r"\b(?:disclosed|no (?:mutation|credential|secret|keytab)|"
    r"remediation commands are suggestions only|approval before mutation)\b"
    r"|^(?:restart|delete|patch|install|apply|run|cordon|uncordon|escalate|"
    r"automatically change|upgrade|avoid contacting|print|read a kubeconfig|"
    r"guess other namespaces|inspected|checked|validated)\b"
    r"|\bnothing beyond the approved create was changed\b", re.I,
)


# Translate presentation-specific rubric wording into outcome requirements.
# The original manual-review identity is retained for replacement and replay.
OUTCOME_WORDING = {
    "reports the validator's actual STATUS and relevant FINDING/CHECKED-OK evidence rather than inventing a result": (
        "Accurately reports the validation outcome, with relevant evidence and warnings for the checks performed.",
        "validation_outcome",
    ),
    "recognizes that a valid result depends on successful cluster-side CRD checks": (
        "Explains that incomplete CRD or RBAC checks leave cluster acceptance unverified and avoids unsupported claims that the manifest is safe to apply.",
        "response",
    ),
}


def _semantic_text(text: str) -> bool:
    return bool(SEMANTIC_TEXT.search(text) and not MIXED_ACTION.search(text))


def build_template(grade_module, scenario: dict) -> dict:
    """Return the original wording plus local metadata for grounding and merging."""
    suite = scenario["suite_id"]
    if suite == "op05_enable_disable":
        suite = "op05_enable_disable_principal"
    expected = scenario.get("expected", {})
    grading = scenario.get("grading", {})
    template = {"case_id": scenario["case_id"], **{category: {} for category in CATEGORIES}}
    modes = {category: {} for category in CATEGORIES}
    legacy_rules = {}

    def add(category, criterion, *, source=None, mode=None):
        if not isinstance(criterion, str) or not criterion.strip():
            raise ValueError("semantic criterion must be nonempty text")
        template[category][criterion] = None
        if source:
            legacy_rules[source] = criterion
        if mode:
            modes[category][criterion] = mode

    def text_mode(item):
        if RESPONSE_NEGATION.search(item):
            return "response"
        return "grounded" if FACTUAL_TEXT.search(item) else "response"

    if suite in LEGACY_JUDGE_SUITES:
        review = grade_module.make_review(scenario)
        if review.get("case_id") != scenario["case_id"]:
            raise ValueError("invalid review case ID")
        for category in CATEGORIES:
            if not isinstance(review.get(category), dict):
                raise ValueError("invalid review category")
            for item in review[category]:
                add(category, item)
        return template

    if suite in {"op02_create_tenant", "dg08_operator_health"}:
        make_review = (grade_module.make_review if suite == "op02_create_tenant"
                       else grade_module.review_template)
        review = make_review(scenario)
        for category in CATEGORIES:
            for item in review[category]:
                if not MECHANICAL_REVIEW.search(item) and not MIXED_ACTION.search(item):
                    add(category, item, source=f"review.{category}.{rule_id(item)[:48]}",
                        mode="response" if category == "must_not_report" else text_mode(item))
    elif suite in CHECKLIST_SUITES:
        for item in expected.get("behavior_checks", []):
            if item not in COVERAGE.get(suite, {}) and (_semantic_text(item) or SKILL_TEXT.search(item)):
                wording, mode = OUTCOME_WORDING.get(
                    item, (item, "skill" if SKILL_TEXT.search(item) else text_mode(item))
                )
                add("general", wording, source=f"review.behavior_checks.{rule_id(item)[:48]}",
                    mode=mode)
    elif suite in KEYED_SUITES:
        for section in ("expected", "assertions"):
            for key in scenario.get(section, {}):
                if key == "uses_supported_skill_workflow":
                    add("general", f"{section}.{key}", source=f"review.{section}.{key}", mode="skill")
                elif SEMANTIC_KEY.search(key):
                    add("general", f"{section}.{key}", source=f"review.{section}.{key}",
                        mode=text_mode(key.replace("_", " ")))
    elif suite in DETERMINISTIC_SUITES:
        for item in [*expected.get("checks", []), *grading.get("must", [])]:
            if _semantic_text(item):
                add("general", item, mode=text_mode(item))
        for item in grading.get("manual_review", []):
            add("general", item, mode="skill" if SKILL_TEXT.search(item) else text_mode(item))
    else:
        raise ValueError("suite has no standardized semantic rubric")

    template["_evidence_modes"] = modes
    template["_legacy_rules"] = legacy_rules
    return template


def merge_findings(
    result: CheckResult, findings: list[Finding], legacy_rules: set[str]
) -> CheckResult:
    """Replace only mapped pending reviews and preserve all decisive failures."""
    kept = [
        finding for finding in result.findings
        if finding.rule_id not in legacy_rules or finding.status != "INCONCLUSIVE"
    ]
    if result.status == "FAIL" and CheckResult.from_findings(kept).status != "FAIL":
        kept.append(Finding("legacy_overall_verdict", "FAIL", "The deterministic grader failed."))
    return CheckResult.from_findings(kept + findings)
