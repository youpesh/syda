import pandas as pd
import pytest
from pydantic import ValidationError

from app.api.generation import _evaluation_report_html, _evaluation_report_payload
from app.evaluation import ai_judge
from app.evaluation.ai_judge import JudgeAuditOutcome
from app.job_queue import LostLease
from app.models.scenario import (
    EvaluationMetric,
    JudgeAuditResult,
    JobStats,
    ScenarioConfiguration,
)
from app.services import generation as generation_service
from app.services.generation import _evaluation_metrics


def _scenario(record_count=30):
    return ScenarioConfiguration.model_validate({
        "title": "Healthcare workflow",
        "description": "Patient diagnosis and claim workflows",
        "recordCount": record_count,
        "secondaryMetric": {"label": "Tables", "value": "2"},
        "workflow": ["Patient", "Claim"],
        "paths": [
            {
                "name": "complete",
                "steps": ["Patient", "Claim"],
                "weight": 1,
                "overrides": {},
            },
            {
                "name": "patient_only",
                "steps": ["Patient"],
                "weight": 1,
                "overrides": {},
            },
        ],
        "rules": ["Diagnosis and procedure should be clinically coherent"],
        "schemas": {
            "Patient": {
                "patient_id": {"type": "integer", "constraints": {"primary_key": True}},
                "age": {"type": "integer", "constraints": {"min": 0, "max": 120}},
                "diagnosis": "text",
            },
            "Claim": {
                "claim_id": {"type": "integer", "constraints": {"primary_key": True}},
                "patient_id": "foreign_key",
                "procedure": "text",
                "__foreign_keys__": {"patient_id": "Patient.patient_id"},
            },
        },
    })


def _tables(count=30, include_incomplete=False):
    patient_rows = []
    claim_rows = []
    for index in range(count):
        instance = f"workflow-{index}"
        patient_rows.append({
            "scenario_instance_id": instance,
            "scenario_path": "complete",
            "patient_id": index,
            "name": f"Sensitive Patient {index}",
            "email": f"patient{index}@example.test",
            "age": 40 + index % 20,
            "diagnosis": "Type 2 diabetes",
        })
        claim_rows.append({
            "scenario_instance_id": instance,
            "scenario_path": "complete",
            "claim_id": 1000 + index,
            "patient_id": index,
            "procedure": "Routine follow-up",
        })
    if include_incomplete:
        patient_rows.append({
            "scenario_instance_id": "patient-only",
            "scenario_path": "complete",
            "patient_id": 999,
            "age": 22,
            "diagnosis": "Asthma",
        })
        patient_rows.append({
            "scenario_instance_id": "valid-short-path",
            "scenario_path": "patient_only",
            "patient_id": 1000,
            "age": 30,
            "diagnosis": "Migraine",
        })
    return {
        "Patient": pd.DataFrame(patient_rows),
        "Claim": pd.DataFrame(claim_rows),
    }


def _stats(judge_audit=None):
    return JobStats.model_validate({
        "causalIntegrity": "100.0%",
        "referentialIntegrity": "100.0%",
        "compliance": "0.850" if judge_audit else "100.0%",
        "recordsGenerated": 60,
        "flaggedRecords": 0,
        "durationSeconds": 1.2,
        "tableRowCounts": {"Patient": 30, "Claim": 30},
        "pathCounts": {"complete": 30},
        "evaluationResult": "pass",
        "evaluationMetrics": [],
        "violations": [],
        **({"judgeAudit": judge_audit.model_dump(by_alias=True)} if judge_audit else {}),
    })


def _structured_audit(
    *,
    score=1.0,
    verdict="pass",
    reasoning="The sampled workflows are semantically plausible.",
    findings=None,
):
    return ai_judge._StructuredJudgeAudit.model_validate({
        "score": score,
        "verdict": verdict,
        "reasoning": reasoning,
        "findings": findings or [],
    })


def _clinical_finding(workflow, legacy_explanation=None):
    patient = workflow["tables"]["Patient"][0]
    claim = workflow["tables"]["Claim"][0]
    finding = {
        "conflictType": "diagnosis_procedure_conflict",
        "workflowId": workflow["workflowId"],
        "evidence": [
            {
                "table": "Patient",
                "field": "diagnosis",
                "observedValue": patient["diagnosis"],
            },
            {
                "table": "Claim",
                "field": "procedure",
                "observedValue": claim["procedure"],
            },
        ],
    }
    if legacy_explanation is not None:
        finding["explanation"] = legacy_explanation
    return finding


def test_judge_audit_result_validates_bounds_and_aliases():
    result = JudgeAuditResult.model_validate({
        "score": 0.85,
        "verdict": "warning",
        "reasoning": "Mostly plausible.",
        "flaggedAnomalies": ["One specialty mismatch."],
    })
    assert result.flagged_anomalies == ["One specialty mismatch."]
    assert result.model_dump(by_alias=True)["flaggedAnomalies"] == ["One specialty mismatch."]
    with pytest.raises(ValidationError):
        JudgeAuditResult(score=1.1, verdict="pass", reasoning="Invalid")


def test_job_stats_remains_compatible_without_judge_audit():
    stats = _stats()
    assert stats.judge_audit is None
    assert "judgeAudit" not in stats.model_dump(by_alias=True)


def test_judge_prompt_separates_semantic_and_deterministic_responsibilities():
    prompt = " ".join(ai_judge._SYSTEM_PROMPT.split())

    assert "Clinical plausibility" in prompt
    assert "Specialty-procedure coherence" in prompt
    assert "Age-diagnosis realism" in prompt
    assert "Cross-table clinical or business coherence" in prompt
    assert "Deterministic validators separately enforce" in prompt
    assert "numeric minimums and maximums" in prompt
    assert "date and temporal ordering" in prompt
    assert "state transitions" in prompt
    assert "referential integrity" in prompt
    assert "Do not re-evaluate those checks" in prompt
    assert "leave it to the deterministic validators" in prompt
    assert "Do not infer lifecycle progression" in prompt
    assert "more common in another population" in prompt
    assert "Cross-domain conflicts require evidence from at least two tables" in prompt
    assert "Assess the complete sample rather than only the worst examples" in prompt
    assert "Do not write a free-text explanation" in prompt
    assert "normally plausible" in prompt
    assert "not by itself evidence of a semantic conflict" in prompt
    assert "Use the most specific applicable conflict type" in prompt
    assert "Opaque billing, diagnosis, procedure, product, or other code-only" in prompt
    assert "Rarity is not contradiction" in prompt
    assert "premature ovarian failure" in prompt
    assert "mere presence of sex or gender is not a conflict" in prompt
    assert "pregnancy care for a cited male patient" in prompt


def test_model_output_schema_requests_only_structured_findings():
    schema = ai_judge._StructuredJudgeAudit.model_json_schema()
    finding_schema = schema["$defs"]["_JudgeFinding"]

    assert set(schema["properties"]) == {"findings"}
    assert set(finding_schema["properties"]) == {
        "conflictType",
        "workflowId",
        "evidence",
    }
    assert "reasoning" not in schema["properties"]
    assert "explanation" not in finding_schema["properties"]


@pytest.mark.parametrize(
    "conflict_type,evidence_roles,evidence_tables",
    [
        (
            "specialty_procedure_conflict",
            {"specialty", "procedure"},
            {"visit", "procedure"},
        ),
        (
            "diagnosis_procedure_conflict",
            {"diagnosis", "procedure"},
            {"visit", "procedure"},
        ),
        ("cross_domain_conflict", set(), {"product", "refund"}),
    ],
)
def test_conflict_types_accept_only_their_required_evidence(
    conflict_type, evidence_roles, evidence_tables
):
    finding = ai_judge._JudgeFinding.model_validate({
        "conflictType": conflict_type,
        "workflowId": "id_workflow",
        "evidence": [
            {"table": "First", "field": "first", "observedValue": "one"},
            {"table": "Second", "field": "second", "observedValue": "two"},
        ],
    })

    ai_judge._validate_finding_scope(finding, evidence_roles, evidence_tables)


@pytest.mark.parametrize(
    "sex,clinical_field,clinical_value",
    [
        ("male", "diagnosis", "Pregnancy requiring prenatal care"),
        ("female", "procedure_name", "Prostate biopsy"),
    ],
)
def test_sex_conflict_accepts_explicitly_incompatible_clinical_concept(
    sex, clinical_field, clinical_value
):
    finding = ai_judge._JudgeFinding.model_validate({
        "conflictType": "sex_clinical_conflict",
        "workflowId": "id_workflow",
        "evidence": [
            {
                "table": "Patient",
                "field": "gender",
                "observedValue": sex,
            },
            {
                "table": "Visit",
                "field": clinical_field,
                "observedValue": clinical_value,
            },
        ],
    })

    ai_judge._validate_finding_scope(
        finding,
        {"sex", "diagnosis" if clinical_field == "diagnosis" else "procedure"},
        {"patient", "visit"},
    )


@pytest.mark.parametrize(
    "sex,clinical_value",
    [
        (
            "female",
            "Declining health in a geriatric patient with pediatric care documentation",
        ),
        ("male", "Routine follow-up for stable diabetes"),
        ("unknown", "Pregnancy requiring prenatal care"),
    ],
)
def test_incidental_or_unsupported_sex_findings_complete_as_pass(
    sex, clinical_value
):
    workflows = [{
        "workflowId": "id_workflow",
        "path": "default",
        "tables": {
            "Patient": [{"gender": sex}],
            "Visit": [{"diagnosis": clinical_value}],
        },
    }]
    audit = _structured_audit(findings=[{
        "conflictType": "sex_clinical_conflict",
        "workflowId": "id_workflow",
        "evidence": [
            {
                "table": "Patient",
                "field": "gender",
                "observedValue": sex,
            },
            {
                "table": "Visit",
                "field": "diagnosis",
                "observedValue": clinical_value,
            },
        ],
    }])

    result = ai_judge._validated_public_audit(audit, workflows)

    assert result.score == 1.0
    assert result.verdict == "pass"
    assert result.flagged_anomalies == []
    assert result.reasoning.endswith("1 model finding did not qualify.")


def test_five_explicit_sex_conflicts_fail_twenty_five_workflow_sample():
    workflows = [
        {
            "workflowId": f"id_workflow_{index}",
            "path": "default",
            "tables": {
                "Patient": [{"gender": "male"}],
                "Visit": [{
                    "diagnosis": (
                        "Pregnancy requiring prenatal care"
                        if index < 5
                        else "Routine preventive visit"
                    )
                }],
            },
        }
        for index in range(25)
    ]
    findings = [
        {
            "conflictType": "sex_clinical_conflict",
            "workflowId": workflow["workflowId"],
            "evidence": [
                {
                    "table": "Patient",
                    "field": "gender",
                    "observedValue": "male",
                },
                {
                    "table": "Visit",
                    "field": "diagnosis",
                    "observedValue": "Pregnancy requiring prenatal care",
                },
            ],
        }
        for workflow in workflows[:5]
    ]

    result = ai_judge._validated_public_audit(
        _structured_audit(findings=findings), workflows
    )

    assert result.score == 0.8
    assert result.verdict == "fail"
    assert len(result.flagged_anomalies) == 5


def test_valid_sex_conflict_survives_nonqualifying_sex_finding():
    workflows = [
        {
            "workflowId": "id_valid",
            "path": "default",
            "tables": {
                "Patient": [{"gender": "male"}],
                "Visit": [{"diagnosis": "Pregnancy requiring prenatal care"}],
            },
        },
        {
            "workflowId": "id_nonqualifying",
            "path": "default",
            "tables": {
                "Patient": [{"gender": "female"}],
                "Visit": [{"diagnosis": "Geriatric patient with pediatric care"}],
            },
        },
    ]
    findings = [
        {
            "conflictType": "sex_clinical_conflict",
            "workflowId": workflow["workflowId"],
            "evidence": [
                {
                    "table": "Patient",
                    "field": "gender",
                    "observedValue": workflow["tables"]["Patient"][0]["gender"],
                },
                {
                    "table": "Visit",
                    "field": "diagnosis",
                    "observedValue": workflow["tables"]["Visit"][0]["diagnosis"],
                },
            ],
        }
        for workflow in workflows
    ]

    result = ai_judge._validated_public_audit(
        _structured_audit(findings=findings), workflows
    )

    assert result.score == 0.5
    assert result.verdict == "fail"
    assert len(result.flagged_anomalies) == 1
    assert "id_valid" in result.flagged_anomalies[0]
    assert "id_nonqualifying" not in result.flagged_anomalies[0]
    assert result.reasoning.endswith("1 model finding did not qualify.")


def test_age_conflict_accepts_explicitly_incompatible_age_label():
    finding = ai_judge._JudgeFinding.model_validate({
        "conflictType": "age_diagnosis_conflict",
        "workflowId": "id_workflow",
        "evidence": [
            {
                "table": "Patient",
                "field": "derived_age_group",
                "observedValue": "older_adult",
            },
            {
                "table": "Visit",
                "field": "diagnosis",
                "observedValue": "Pediatric check-up",
            },
        ],
    })

    ai_judge._validate_finding_scope(
        finding,
        {"age", "diagnosis"},
        {"patient", "visit"},
    )


@pytest.mark.parametrize(
    "age_group,diagnosis",
    [
        ("young_adult", "Menopause symptoms at age 18"),
        ("18-20", "Premature ovarian failure"),
        ("young_adult", "Early-onset osteoporosis"),
    ],
)
def test_rare_but_possible_age_findings_complete_as_pass(age_group, diagnosis):
    workflows = [{
        "workflowId": "id_workflow",
        "path": "default",
        "tables": {
            "Patient": [{"derived_age_group": age_group}],
            "Visit": [{"diagnosis": diagnosis}],
        },
    }]
    audit = _structured_audit(findings=[{
        "conflictType": "age_diagnosis_conflict",
        "workflowId": "id_workflow",
        "evidence": [
            {
                "table": "Patient",
                "field": "derived_age_group",
                "observedValue": age_group,
            },
            {
                "table": "Visit",
                "field": "diagnosis",
                "observedValue": diagnosis,
            },
        ],
    }])

    result = ai_judge._validated_public_audit(audit, workflows)

    assert result.score == 1.0
    assert result.verdict == "pass"
    assert result.flagged_anomalies == []
    assert result.reasoning == (
        "No validated semantic anomalies were found across 1 sampled workflow. "
        "1 model finding did not qualify."
    )


@pytest.mark.parametrize(
    "age_group,diagnosis",
    [
        ("older_adult", "Pediatric check-up"),
        ("child", "Geriatric assessment"),
    ],
)
def test_explicit_age_restriction_conflicts_remain_anomalies(age_group, diagnosis):
    workflows = [{
        "workflowId": "id_workflow",
        "path": "default",
        "tables": {
            "Patient": [{"derived_age_group": age_group}],
            "Visit": [{"diagnosis": diagnosis}],
        },
    }]
    audit = _structured_audit(findings=[{
        "conflictType": "age_diagnosis_conflict",
        "workflowId": "id_workflow",
        "evidence": [
            {
                "table": "Patient",
                "field": "derived_age_group",
                "observedValue": age_group,
            },
            {
                "table": "Visit",
                "field": "diagnosis",
                "observedValue": diagnosis,
            },
        ],
    }])

    result = ai_judge._validated_public_audit(audit, workflows)

    assert result.score == 0.0
    assert result.verdict == "fail"
    assert len(result.flagged_anomalies) == 1
    assert "age group conflicts with the diagnosis" in result.flagged_anomalies[0]


def test_valid_age_conflict_survives_nonqualifying_age_finding():
    workflows = [
        {
            "workflowId": "id_valid",
            "path": "default",
            "tables": {
                "Patient": [{"derived_age_group": "older_adult"}],
                "Visit": [{"diagnosis": "Pediatric check-up"}],
            },
        },
        {
            "workflowId": "id_nonqualifying",
            "path": "default",
            "tables": {
                "Patient": [{"derived_age_group": "young_adult"}],
                "Visit": [{"diagnosis": "Premature ovarian failure"}],
            },
        },
    ]
    findings = [
        {
            "conflictType": "age_diagnosis_conflict",
            "workflowId": workflow["workflowId"],
            "evidence": [
                {
                    "table": "Patient",
                    "field": "derived_age_group",
                    "observedValue": workflow["tables"]["Patient"][0][
                        "derived_age_group"
                    ],
                },
                {
                    "table": "Visit",
                    "field": "diagnosis",
                    "observedValue": workflow["tables"]["Visit"][0]["diagnosis"],
                },
            ],
        }
        for workflow in workflows
    ]

    result = ai_judge._validated_public_audit(
        _structured_audit(findings=findings),
        workflows,
    )

    assert result.score == 0.5
    assert result.verdict == "fail"
    assert len(result.flagged_anomalies) == 1
    assert "id_valid" in result.flagged_anomalies[0]
    assert "id_nonqualifying" not in result.flagged_anomalies[0]
    assert result.reasoning.endswith("1 model finding did not qualify.")


@pytest.mark.parametrize(
    "conflict_type,evidence_roles,evidence_tables",
    [
        ("age_diagnosis_conflict", {"diagnosis"}, {"patient", "visit"}),
        ("sex_clinical_conflict", {"sex"}, {"patient", "visit"}),
        ("specialty_procedure_conflict", {"procedure"}, {"visit", "procedure"}),
        ("diagnosis_procedure_conflict", {"diagnosis"}, {"visit", "procedure"}),
        ("cross_domain_conflict", set(), {"refund"}),
    ],
)
def test_conflict_types_reject_incomplete_evidence(
    conflict_type, evidence_roles, evidence_tables
):
    finding = ai_judge._JudgeFinding.model_validate({
        "conflictType": conflict_type,
        "workflowId": "id_workflow",
        "evidence": [
            {"table": "First", "field": "first", "observedValue": "one"},
            {"table": "Second", "field": "second", "observedValue": "two"},
        ],
    })

    with pytest.raises(ValueError):
        ai_judge._validate_finding_scope(finding, evidence_roles, evidence_tables)


def test_workflow_sampling_is_path_aware_deterministic_and_minimized():
    tables = _tables(30, include_incomplete=True)
    scenario = _scenario(32)
    first = ai_judge.sample_complete_workflows("job-1", tables, scenario)
    second = ai_judge.sample_complete_workflows("job-1", tables, scenario)

    assert first == second
    assert len(first) == 30
    assert all(item["workflowId"].startswith("id_") for item in first)
    serialized = str(first)
    assert "Sensitive Patient" not in serialized
    assert "@example.test" not in serialized
    assert "scenario_instance_id" not in serialized
    assert "scenario_path" not in serialized
    assert "patient_id" not in serialized
    assert "claim_id" not in serialized
    assert all(
        row["age_group"] in {
            "young_adult", "adult", "older_adult", "senior"
        }
        for workflow in first
        for row in workflow["tables"]["Patient"]
    )

    complete = ai_judge.complete_workflows(tables, scenario)
    short_path = next(item for item in complete if item["path"] == "patient_only")
    assert set(short_path["tables"]) == {"Patient"}
    assert len(complete) == 31


def test_semantic_projection_isolated_from_source_and_deterministic_fields():
    scenario = _scenario(30)
    scenario.schemas["Patient"]["birth_date"] = "date"
    scenario.schemas["Patient"]["risk_score"] = {
        "type": "float",
        "constraints": {"min": 0.0, "max": 1.0},
    }
    scenario.schemas["Claim"].update({
        "claim_date": "date",
        "billed_amount": {"type": "float", "constraints": {"min": 100}},
        "status": "text",
    })
    tables = _tables()
    tables["Patient"]["birth_date"] = "1980-01-02"
    tables["Patient"]["risk_score"] = 0.75
    tables["Claim"]["claim_date"] = "2026-11-10"
    tables["Claim"]["billed_amount"] = 450.0
    tables["Claim"]["status"] = "approved"
    original_tables = {name: frame.copy(deep=True) for name, frame in tables.items()}
    original_scenario = scenario.model_copy(deep=True)

    workflows = ai_judge.complete_workflows(tables, scenario)
    serialized = str(workflows)

    assert "1980-01-02" not in serialized
    assert "2026-11-10" not in serialized
    assert "risk_score" not in serialized
    assert "billed_amount" not in serialized
    assert "patient_id" not in serialized
    assert "claim_id" not in serialized
    assert "approved" not in serialized
    assert "status" not in serialized
    assert "diagnosis" in serialized
    assert "procedure" in serialized
    assert "age_group" in serialized
    assert "derived_age_group" in serialized
    for table_name, original in original_tables.items():
        pd.testing.assert_frame_equal(tables[table_name], original)
    assert scenario == original_scenario


def test_semantic_projection_excludes_opaque_codes_but_keeps_descriptions():
    projected = ai_judge._semantic_row(
        {
            "procedure_name": "99214",
            "procedure_description": "Established patient office visit",
            "diagnosis_code": "E11.9",
            "diagnosis_description": "Type 2 diabetes mellitus",
            "product_sku": "sku-023",
            "specialty": "Endocrinology",
        },
        {
            "procedure_name": "text",
            "procedure_description": "text",
            "diagnosis_code": "text",
            "diagnosis_description": "text",
            "product_sku": "text",
            "specialty": "text",
        },
    )

    assert "procedure_name" not in projected
    assert "diagnosis_code" not in projected
    assert "product_sku" not in projected
    assert projected["procedure_description"] == "Established patient office visit"
    assert projected["diagnosis_description"] == "Type 2 diabetes mellitus"
    assert projected["specialty"] == "Endocrinology"


def test_diagnosis_table_labels_survive_projection_and_ground_findings():
    projected = ai_judge._semantic_row(
        {"icd10": "M81.0", "diagnosis_icd10cm": "M81.0", "name": "Early-onset osteoporosis"},
        None,
        "Diagnosis",
    )
    assert projected == {"name": "Early-onset osteoporosis"}
    assert ai_judge._semantic_row({"name": "Synthetic Patient"}, None, "Patient") == {}

    workflow = {
        "workflowId": "id_workflow",
        "tables": {
            "Patient": [{"age_group": "young_adult"}],
            "Diagnosis": [projected],
        },
    }
    audit = _structured_audit(findings=[{
        "conflictType": "age_diagnosis_conflict",
        "workflowId": "id_workflow",
        "evidence": [
            {"table": "Patient", "field": "age_group", "observedValue": "young_adult"},
            {"table": "Diagnosis", "field": "name", "observedValue": projected["name"]},
        ],
    }])
    result = ai_judge._validated_public_audit(audit, [workflow])
    assert result.verdict == "pass"
    assert result.flagged_anomalies == []
    assert "1 model finding did not qualify" in result.reasoning


def test_code_only_diagnosis_skips_model_and_explains_report(monkeypatch):
    tables = _tables(25)
    tables["Patient"] = tables["Patient"].drop(columns=["diagnosis"])
    tables["Diagnosis"] = tables.pop("Claim").drop(columns=["procedure"])
    tables["Diagnosis"]["icd10"] = "M81.0"
    scenario = _scenario(25)
    scenario.workflow = ["Patient", "Diagnosis"]
    scenario.paths[0].steps = scenario.workflow
    scenario.schemas["Patient"].pop("diagnosis")
    scenario.schemas.pop("Claim")
    scenario.schemas["Diagnosis"] = {"icd10": "text"}

    def unexpected_request(*_):
        pytest.fail("A code-only diagnosis must not trigger a model request.")

    monkeypatch.setattr(ai_judge, "_request_structured_audit", unexpected_request)
    outcome = ai_judge.run_ai_judge_audit(
        "job-1", tables, scenario, {"id": "openai", "model": "judge-model", "key": "secret"}
    )
    assert outcome.status == "insufficient_data"
    assert outcome.sampled_workflows == 25
    assert outcome.result is None
    stats = _stats()
    stats.evaluation_metrics = [
        EvaluationMetric(
            key="semantic_correctness", label="Semantic correctness", status="pass",
            value="100.0%", detail=outcome.detail, violations=0,
        )
    ]
    assert "AI Judge not evaluated: insufficient descriptive clinical evidence" in (
        _evaluation_report_html("job-1", stats)
    )
    assert "judgeAudit" not in _evaluation_report_payload("job-1", stats)


@pytest.mark.parametrize("sample_size", [24, 51])
def test_sample_size_must_remain_within_card_scope(sample_size):
    with pytest.raises(ValueError, match="between 25 and 50"):
        ai_judge.sample_complete_workflows(
            "job-1", _tables(), _scenario(), sample_size=sample_size
        )


def test_offline_provider_skips_without_invoking_judge(monkeypatch):
    monkeypatch.setattr(
        ai_judge,
        "_request_structured_audit",
        lambda *_: pytest.fail("provider request should not run"),
    )
    outcome = ai_judge.run_ai_judge_audit(
        "job-1", _tables(), _scenario(), {"id": "offline"}
    )
    assert outcome.status == "not_configured"
    assert outcome.result is None


def test_audit_requires_at_least_card_minimum_complete_workflows(monkeypatch):
    monkeypatch.setattr(
        ai_judge,
        "_request_structured_audit",
        lambda *_: pytest.fail("provider request should not run"),
    )
    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(24),
        _scenario(24),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )
    assert outcome.status == "insufficient_data"
    assert outcome.result is None
    assert outcome.sampled_workflows == 24
    assert "only 24 complete workflow instances" in outcome.detail
    assert "at least 25 are required" in outcome.detail


@pytest.mark.parametrize(
    "available,sample_size,expected",
    [
        (25, 30, 25),
        (29, 30, 29),
        (30, 30, 30),
        (31, 30, 30),
        (40, 50, 40),
        (51, 50, 50),
    ],
)
def test_audit_sampling_uses_inclusive_target_boundary(
    monkeypatch, available, sample_size, expected
):
    monkeypatch.setattr(
        ai_judge,
        "_request_structured_audit",
        lambda *_: _structured_audit(),
    )
    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(available),
        _scenario(available),
        {"id": "openai", "model": "judge-model", "key": "secret"},
        sample_size=sample_size,
    )
    assert outcome.status == "completed"
    assert outcome.sampled_workflows == expected


def test_provider_failure_is_contained_by_judge_boundary(monkeypatch):
    def fail(*_):
        raise TimeoutError("provider timed out with sensitive response text")

    monkeypatch.setattr(ai_judge, "_request_structured_audit", fail)
    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(),
        _scenario(),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )
    assert outcome.status == "unavailable"
    assert outcome.result is None
    assert "deterministic semantic checks were retained" in outcome.detail


def test_out_of_scope_reversed_date_audit_is_discarded(monkeypatch):
    workflows = ai_judge.sample_complete_workflows(
        "job-1", _tables(), _scenario()
    )
    workflow_id = workflows[0]["workflowId"]
    invalid_audit = _structured_audit(
        score=0.0,
        verdict="fail",
        reasoning=(
            "A diagnosis date of 2026-11-09 occurs after a claim date of "
            "2026-11-10."
        ),
        findings=[{
            "conflictType": "cross_domain_conflict",
            "workflowId": workflow_id,
            "evidence": [
                {
                    "table": "Claim",
                    "field": "claim_date",
                    "observedValue": "2026-11-10",
                },
                {
                    "table": "Patient",
                    "field": "diagnosis",
                    "observedValue": "Type 2 diabetes",
                },
            ],
            "explanation": (
                "Policy start date 2026-11-03 is after claim date 2026-11-06."
            ),
        }],
    )
    monkeypatch.setattr(
        ai_judge, "_request_structured_audit", lambda *_: invalid_audit
    )

    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(),
        _scenario(),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )

    assert outcome.status == "unavailable"
    assert outcome.result is None
    assert outcome.sampled_workflows == 30
    assert "deterministic semantic checks were retained" in outcome.detail


@pytest.mark.parametrize(
    "reasoning,explanation",
    [
        (
            "The workflows lack temporal coherence and status progression.",
            "Repeated status values show no progression to discharge.",
        ),
        (
            "Type 2 diabetes is more prevalent in older groups.",
            "The diagnosis is more prevalent in an older age group.",
        ),
        (
            "The procedure is unsupported without further clinical context.",
            "The procedure is not typically used without additional symptoms.",
        ),
        (
            "The treatment description lacks specificity.",
            "The procedure lacks specificity for the diagnosis.",
        ),
    ],
)
def test_grounded_findings_ignore_untrusted_model_wording(
    monkeypatch, reasoning, explanation
):
    workflows = ai_judge.sample_complete_workflows(
        "job-1", _tables(), _scenario()
    )
    audit = _structured_audit(
        score=0.5,
        verdict="warning",
        reasoning=reasoning,
        findings=[_clinical_finding(workflows[0], explanation)],
    )
    monkeypatch.setattr(
        ai_judge, "_request_structured_audit", lambda *_: audit
    )

    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(),
        _scenario(),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )

    assert outcome.status == "completed"
    assert outcome.result is not None
    assert outcome.result.score == 0.967
    assert outcome.result.verdict == "warning"
    assert len(outcome.result.flagged_anomalies) == 1
    anomaly = outcome.result.flagged_anomalies[0]
    assert "diagnosis does not coherently support the procedure" in anomaly
    assert explanation not in anomaly
    assert reasoning not in outcome.result.reasoning


def test_finding_must_cite_fields_required_by_conflict_type(monkeypatch):
    workflows = ai_judge.sample_complete_workflows(
        "job-1", _tables(), _scenario()
    )
    procedure = workflows[0]["tables"]["Claim"][0]["procedure"]
    diagnosis = workflows[0]["tables"]["Patient"][0]["diagnosis"]
    invalid_audit = _structured_audit(
        score=0.6,
        verdict="warning",
        reasoning="One specialty and procedure combination is contradictory.",
        findings=[{
            "conflictType": "specialty_procedure_conflict",
            "workflowId": workflows[0]["workflowId"],
            "evidence": [
                {
                    "table": "Claim",
                    "field": "procedure",
                    "observedValue": procedure,
                },
                {
                    "table": "Patient",
                    "field": "diagnosis",
                    "observedValue": diagnosis,
                },
            ],
            "explanation": "The specialty contradicts the procedure.",
        }],
    )
    monkeypatch.setattr(
        ai_judge, "_request_structured_audit", lambda *_: invalid_audit
    )

    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(),
        _scenario(),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )

    assert outcome.status == "unavailable"
    assert outcome.result is None


def test_uncited_model_demographic_wording_is_not_published(monkeypatch):
    scenario = _scenario()
    scenario.schemas["Patient"]["sex"] = "text"
    tables = _tables()
    tables["Patient"]["sex"] = "male"
    workflows = ai_judge.sample_complete_workflows("job-1", tables, scenario)
    audit = _structured_audit(
        score=0.0,
        verdict="fail",
        reasoning="One diagnosis and procedure pairing is clinically contradictory.",
        findings=[_clinical_finding(
            workflows[0],
            "This procedure is clinically contradictory for a male patient.",
        )],
    )
    monkeypatch.setattr(
        ai_judge, "_request_structured_audit", lambda *_: audit
    )

    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        tables,
        scenario,
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )

    assert outcome.status == "completed"
    assert outcome.result is not None
    assert len(outcome.result.flagged_anomalies) == 1
    assert "male patient" not in outcome.result.flagged_anomalies[0]
    assert "diagnosis does not coherently support the procedure" in (
        outcome.result.flagged_anomalies[0]
    )


@pytest.mark.parametrize(
    "affected,expected_score,expected_verdict",
    [
        (0, 1.0, "pass"),
        (2, 0.92, "warning"),
        (5, 0.8, "fail"),
        (10, 0.6, "fail"),
    ],
)
def test_judge_score_and_verdict_are_calibrated_across_complete_sample(
    affected, expected_score, expected_verdict
):
    workflows = ai_judge.sample_complete_workflows(
        "job-1", _tables(25), _scenario(25)
    )
    structured = _structured_audit(
        score=0.0 if affected else 1.0,
        verdict="fail" if affected else "pass",
        reasoning=(
            "Supported clinical contradictions were found."
            if affected
            else "The sampled workflows are semantically plausible."
        ),
        findings=[_clinical_finding(workflow) for workflow in workflows[:affected]],
    )

    result = ai_judge._validated_public_audit(structured, workflows)

    assert result.score == expected_score
    assert result.verdict == expected_verdict
    assert len(result.flagged_anomalies) == affected


def test_multiple_findings_for_one_workflow_count_once_in_calibration():
    workflows = ai_judge.sample_complete_workflows(
        "job-1", _tables(25), _scenario(25)
    )
    workflow = workflows[0]
    patient = workflow["tables"]["Patient"][0]
    claim = workflow["tables"]["Claim"][0]
    findings = [
        _clinical_finding(workflow),
        {
            "conflictType": "cross_domain_conflict",
            "workflowId": workflow["workflowId"],
            "evidence": [
                {
                    "table": "Patient",
                    "field": "diagnosis",
                    "observedValue": patient["diagnosis"],
                },
                {
                    "table": "Claim",
                    "field": "procedure",
                    "observedValue": claim["procedure"],
                },
            ],
            "explanation": "The cross-table diagnosis and procedure conflict.",
        },
    ]
    structured = _structured_audit(
        score=0.0,
        verdict="fail",
        reasoning="Two supported contradictions affect one workflow.",
        findings=findings,
    )

    result = ai_judge._validated_public_audit(structured, workflows)

    assert result.score == 0.96
    assert result.verdict == "warning"
    assert len(result.flagged_anomalies) == 2


def test_supported_findings_survive_invalid_findings_and_model_reasoning():
    workflows = ai_judge.sample_complete_workflows(
        "job-1", _tables(25), _scenario(25)
    )
    valid_finding = _clinical_finding(workflows[0])
    invalid_finding = _clinical_finding(
        workflows[1],
        "The procedure is not typically used without further clinical context.",
    )
    invalid_finding["evidence"][1]["observedValue"] = "Fabricated procedure"
    structured = _structured_audit(
        score=0.0,
        verdict="fail",
        reasoning="A date occurs after another date and violates temporal ordering.",
        findings=[valid_finding, invalid_finding],
    )

    result = ai_judge._validated_public_audit(structured, workflows)

    assert result.score == 0.96
    assert result.verdict == "warning"
    assert len(result.flagged_anomalies) == 1
    assert workflows[0]["workflowId"] in result.flagged_anomalies[0]
    assert workflows[1]["workflowId"] not in result.flagged_anomalies[0]
    assert result.reasoning == (
        "1 validated semantic anomaly was found across 1 of 25 sampled workflows. "
        "1 model finding did not qualify."
    )
    assert "temporal ordering" not in result.reasoning
    assert "not typically used" not in result.flagged_anomalies[0]
    assert "diagnosis does not coherently support the procedure" in (
        result.flagged_anomalies[0]
    )


@pytest.mark.parametrize(
    "table,field,value",
    [
        ("Unknown", "diagnosis", "Type 2 diabetes"),
        ("Patient", "unknown_field", "Type 2 diabetes"),
        ("Patient", "diagnosis", "Fabricated diagnosis"),
    ],
)
def test_ungrounded_judge_evidence_is_discarded(
    monkeypatch, caplog, table, field, value
):
    workflows = ai_judge.sample_complete_workflows(
        "job-1", _tables(), _scenario()
    )
    procedure = workflows[0]["tables"]["Claim"][0]["procedure"]
    invalid_audit = _structured_audit(
        score=0.4,
        verdict="warning",
        reasoning="One clinical relationship needs review.",
        findings=[{
            "conflictType": "diagnosis_procedure_conflict",
            "workflowId": workflows[0]["workflowId"],
            "evidence": [
                {
                    "table": table,
                    "field": field,
                    "observedValue": value,
                },
                {
                    "table": "Claim",
                    "field": "procedure",
                    "observedValue": procedure,
                },
            ],
            "explanation": "The cited clinical relationship is unsupported.",
        }],
    )
    monkeypatch.setattr(
        ai_judge, "_request_structured_audit", lambda *_: invalid_audit
    )

    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(),
        _scenario(),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )

    assert outcome.status == "unavailable"
    assert outcome.result is None
    assert "stage=evidence_validation" in caplog.text
    assert ("unknown_field" if table == "Unknown" or field == "unknown_field"
            else "value_mismatch") in caplog.text
    assert value not in caplog.text


def test_invalid_structured_response_logs_parsing_stage_without_payload(monkeypatch, caplog):
    def invalid_response(*_):
        return ai_judge._StructuredJudgeAudit.model_validate({"findings": "PRIVATE_TEXT"})

    monkeypatch.setattr(ai_judge, "_request_structured_audit", invalid_response)
    outcome = ai_judge.run_ai_judge_audit(
        "job-1", _tables(), _scenario(),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )
    assert outcome.status == "unavailable"
    assert "stage=response_parsing" in caplog.text
    assert "PRIVATE_TEXT" not in caplog.text


def test_unavailable_judge_does_not_change_other_evaluation_results():
    scenario = _scenario(3)
    scenario.paths = scenario.paths[:1]
    tables = _tables(3)

    baseline_metrics, baseline_result, baseline_total, baseline_records = (
        _evaluation_metrics(
            tables,
            scenario.schemas,
            scenario,
            return_details=True,
        )
    )
    unavailable_metrics, unavailable_result, unavailable_total, unavailable_records = (
        _evaluation_metrics(
            tables,
            scenario.schemas,
            scenario,
            return_details=True,
            judge_audit=None,
            judge_detail=(
                "AI Judge was unavailable; deterministic semantic checks were retained."
            ),
        )
    )

    baseline_non_judge = {
        metric.key: metric.model_dump(by_alias=True)
        for metric in baseline_metrics
        if metric.key != "semantic_correctness"
    }
    unavailable_non_judge = {
        metric.key: metric.model_dump(by_alias=True)
        for metric in unavailable_metrics
        if metric.key != "semantic_correctness"
    }
    assert unavailable_non_judge == baseline_non_judge
    assert unavailable_result == baseline_result
    assert unavailable_total == baseline_total
    assert unavailable_records == baseline_records


def test_successful_audit_uses_minimized_workflows(monkeypatch):
    captured = {}
    workflow_id = ai_judge.sample_complete_workflows(
        "job-1", _tables(), _scenario()
    )[0]["workflowId"]

    def respond(provider, prompt):
        captured["provider"] = provider
        captured["prompt"] = prompt
        return _structured_audit(
            score=0.82,
            verdict="warning",
            reasoning="One diagnosis and procedure pairing needs review.",
            findings=[{
                "conflictType": "diagnosis_procedure_conflict",
                "workflowId": workflow_id,
                "evidence": [
                    {
                        "table": "Patient",
                        "field": "diagnosis",
                        "observedValue": "Type 2 diabetes",
                    },
                    {
                        "table": "Claim",
                        "field": "procedure",
                        "observedValue": "Routine follow-up",
                    },
                ],
                "explanation": "The diagnosis and procedure pairing needs review.",
            }],
        )

    monkeypatch.setattr(ai_judge, "_request_structured_audit", respond)
    outcome = ai_judge.run_ai_judge_audit(
        "job-1",
        _tables(),
        _scenario(),
        {"id": "openai", "model": "judge-model", "key": "secret"},
    )
    assert outcome.status == "completed"
    assert outcome.sampled_workflows == 30
    assert outcome.result and outcome.result.verdict == "warning"
    assert len(outcome.result.flagged_anomalies) == 1
    assert workflow_id in outcome.result.flagged_anomalies[0]
    assert "Sensitive Patient" not in captured["prompt"]
    assert "@example.test" not in captured["prompt"]
    assert "secret" not in captured["prompt"]
    assert "Declared rules:" not in captured["prompt"]


@pytest.mark.parametrize(
    "verdict,expected_status,expected_result",
    [("pass", "pass", "partial"), ("warning", "pass", "partial"), ("fail", "fail", "fail")],
)
def test_judge_verdict_composes_with_semantic_correctness(
    verdict, expected_status, expected_result
):
    scenario = _scenario(3)
    scenario.paths = scenario.paths[:1]
    tables = _tables(3)
    tables["Patient"]["age"] = 40
    audit = JudgeAuditResult(
        score=0.4 if verdict == "fail" else 0.8,
        verdict=verdict,
        reasoning="Structured audit result.",
        flaggedAnomalies=["Workflow wf-123: procedure conflicts with diagnosis."],
    )
    metrics, result, _, _ = _evaluation_metrics(
        tables,
        scenario.schemas,
        scenario,
        return_details=True,
        judge_audit=audit,
    )
    semantic = next(item for item in metrics if item.key == "semantic_correctness")
    assert semantic.status == expected_status
    assert semantic.value == f"{audit.score:.3f}"
    assert semantic.violations == 0
    assert semantic.detail == (
        f"AI Judge verdict: {verdict}; deterministic constraints passed. "
        "1 anomaly flagged. See AI Judge Audit above."
    )
    assert audit.reasoning not in semantic.detail
    assert result == expected_result


def test_deterministic_semantic_failure_wins_over_judge_pass():
    scenario = _scenario(1)
    tables = _tables(1)
    tables["Patient"].loc[0, "age"] = 150
    audit = JudgeAuditResult(score=0.95, verdict="pass", reasoning="Looks plausible.")
    metrics, result, _, _ = _evaluation_metrics(
        tables,
        scenario.schemas,
        scenario,
        return_details=True,
        judge_audit=audit,
    )
    semantic = next(item for item in metrics if item.key == "semantic_correctness")
    assert semantic.status == "fail"
    assert semantic.violations == 1
    assert semantic.detail == (
        "AI Judge verdict: pass; deterministic constraints failed. "
        "0 anomalies flagged. See AI Judge Audit above."
    )
    assert audit.reasoning not in semantic.detail
    assert result == "fail"


def test_report_payload_and_html_include_escaped_judge_audit():
    anomalies = [
        "Specialty <img src=x onerror=alert(1)> mismatch.",
        *[
            f"Workflow id_{index:02d}: evidence-supported anomaly {index}."
            for index in range(1, 12)
        ],
    ]
    audit = JudgeAuditResult(
        score=0.85,
        verdict="warning",
        reasoning="Review <script>alert('reason')</script> carefully.",
        flaggedAnomalies=anomalies,
    )
    stats = _stats(audit)
    payload = _evaluation_report_payload("job-1", stats)
    report = _evaluation_report_html("job-1", stats)

    assert payload["schemaVersion"] == "1.0"
    assert payload["judgeAudit"]["flaggedAnomalies"] == audit.flagged_anomalies
    assert len(payload["judgeAudit"]["flaggedAnomalies"]) == 12
    assert "AI Judge Audit" in report
    assert "0.85 / 1.00" in report
    assert 'class="judge-reasoning"' in report
    assert ".judge-score,.judge-reasoning{color:var(--text)}" in report
    assert "Flagged anomalies (12)" in report
    assert "Workflow id_11: evidence-supported anomaly 11." in report
    assert "&lt;script&gt;" in report
    assert "&lt;img" in report
    assert "<script>alert('reason')</script>" not in report


def test_historical_report_omits_json_audit_and_explains_html_state():
    stats = _stats()
    assert "judgeAudit" not in _evaluation_report_payload("historical", stats)
    assert "An AI Judge audit was not recorded for this run" in _evaluation_report_html(
        "historical", stats
    )


def test_unavailable_judge_report_explains_evidence_validation_fallback():
    stats = _stats()
    stats.evaluation_metrics = [
        EvaluationMetric(
            key="semantic_correctness",
            label="Semantic correctness",
            status="pass",
            value="100.0%",
            detail=(
                "Checks declared numeric minimum and maximum constraints. "
                "AI Judge was unavailable; deterministic semantic checks were retained."
            ),
            violations=0,
        )
    ]

    report = _evaluation_report_html("unavailable", stats)

    assert "AI Judge response was unavailable or did not pass evidence validation" in report
    assert "Deterministic evaluation results were retained" in report
    assert "audit was not recorded" not in report


def test_judge_provider_failure_does_not_fail_or_retry_generation(monkeypatch, tmp_path):
    scenario = _scenario(30)
    scenario.paths = scenario.paths[:1]
    scenario.schemas["Patient"].pop("age")
    monkeypatch.setattr(
        generation_service,
        "SyntheticDataGenerator",
        lambda **_: generation_service._LocalTableGenerator(),
    )

    def fail_request(*_):
        raise TimeoutError("judge provider unavailable")

    monkeypatch.setattr(ai_judge, "_request_structured_audit", fail_request)
    updates = []
    generation_service.run_generation(
        "job-provider-failure",
        scenario,
        {"id": "openai", "model": "judge-model", "key": "secret", "base_url": None},
        output_dir=tmp_path,
        update_job=lambda _, values: updates.append(values),
    )

    assert updates[-1]["status"] == "complete"
    assert "judgeAudit" not in updates[-1]["stats"]
    semantic = next(
        metric for metric in updates[-1]["stats"]["evaluationMetrics"]
        if metric["key"] == "semantic_correctness"
    )
    assert "AI Judge was unavailable" in semantic["detail"]
    assert list(tmp_path.glob("*.csv"))


def test_valid_judge_failure_uses_existing_quality_gate(monkeypatch, tmp_path):
    scenario = _scenario(3)
    scenario.schemas["Patient"].pop("age")
    audit = JudgeAuditResult(
        score=0.2,
        verdict="fail",
        reasoning="The sampled workflows are implausible.",
        flaggedAnomalies=["Diagnosis and procedure conflict."],
    )
    monkeypatch.setattr(
        generation_service,
        "run_ai_judge_audit",
        lambda *_args, **_kwargs: JudgeAuditOutcome(
            result=audit,
            status="completed",
            detail="AI Judge evaluated 3 complete workflow instances.",
            sampled_workflows=3,
        ),
    )
    updates = []
    generation_service.run_generation(
        "job-judge-fail",
        scenario,
        {"id": "offline"},
        output_dir=tmp_path,
        update_job=lambda _, values: updates.append(values),
    )

    assert updates[-1]["status"] == "failed"
    assert updates[-1]["stats"]["judgeAudit"]["verdict"] == "fail"
    assert not list(tmp_path.glob("*.csv"))


def test_lost_lease_before_judge_is_not_swallowed(monkeypatch, tmp_path):
    monkeypatch.setattr(
        generation_service,
        "run_ai_judge_audit",
        lambda *_args, **_kwargs: pytest.fail("cancelled job must not call the Judge"),
    )

    def update_job(_, values):
        if values.get("progress") == 88:
            raise LostLease("cancelled")

    with pytest.raises(LostLease):
        generation_service.run_generation(
            "job-cancelled",
            _scenario(3),
            {"id": "offline"},
            output_dir=tmp_path,
            update_job=update_job,
        )
