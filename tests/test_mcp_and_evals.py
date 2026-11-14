"""Tests for Slainte-Scan-MCP tools, W3C OpenTelemetry trace bridge, flagship agents, and /evals."""

from __future__ import annotations

import os
import re
import sys

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_FRONTEND_DIR = os.path.join(_REPO_ROOT, "frontend")
for _p in (_REPO_ROOT, _FRONTEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agents.clinical.clinical_coding import ClinicalCodingAgent
from agents.governance.bola_redteam import BolaRedTeamAgent
from agents.mcp_tracer import SlainteMcpBridge, load_local_mcp_registry
from evals.benchmark_runner import run_benchmark_suite


def test_mcp_registry_exposes_all_twelve_tools():
    registry = load_local_mcp_registry()
    expected = {
        "scan_clinical_schema",
        "resolve_terminology",
        "calculate_mts_category",
        "calculate_news2_score",
        "check_drug_allergy_contraindications",
        "validate_fhir_resource",
        "generate_fhir_bundle",
        "ingest_handwritten_note",
        "verify_rfc1918_sandbox_target",
        "prune_fhir_capability_compartments",
        "audit_patient_coding_comorbidities",
        "verify_coding_evidence_citation",
    }
    assert expected.issubset(set(registry.keys()))


def test_rfc1918_ssrf_guardrail_blocks_external_and_metadata():
    registry = load_local_mcp_registry()
    rfc_fn = registry["verify_rfc1918_sandbox_target"]

    assert rfc_fn("http://127.0.0.1:8000")["allowed"] is True
    assert rfc_fn("http://10.20.30.40:8082/fhir")["allowed"] is True
    assert rfc_fn("http://192.168.10.5:8000")["allowed"] is True

    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/",
        "https://8.8.8.8/",
        "https://evil-exfil.example.com/fhir",
        "file:///etc/passwd",
        "",
    ):
        res = rfc_fn(blocked)
        assert res["allowed"] is False
        assert res["verdict"] == "GUARDRAIL_BLOCKED"


def test_coding_citation_guardrail_rejects_uncited_and_hallucinated_claims():
    registry = load_local_mcp_registry()
    audit_fn = registry["audit_patient_coding_comorbidities"]
    cite_fn = registry["verify_coding_evidence_citation"]

    observations = [
        {
            "resourceType": "Observation",
            "id": "obs-egfr-36",
            "code": {"coding": [{"system": "http://loinc.org", "code": "33914-3", "display": "eGFR"}]},
            "valueQuantity": {"value": 36, "unit": "mL/min/1.73m2"},
        }
    ]
    report = audit_fn("P101", "Mary Walsh", conditions=[], observations=observations)
    assert len(report["gaps"]) == 1
    valid_gap = report["gaps"][0]
    assert cite_fn(valid_gap, observations)["approved"] is True

    hallucinated = {"rule_id": "HIPE-SEP-04", "icd10_code": "A41.9", "evidence_ref": "Observation/fabricated-999"}
    blocked = cite_fn(hallucinated, observations)
    assert blocked["approved"] is False
    assert blocked["verdict"] == "GUARDRAIL_BLOCKED"

    normal_obs = [
        {
            "resourceType": "Observation",
            "id": "obs-egfr-88",
            "code": {"coding": [{"code": "33914-3"}]},
            "valueQuantity": {"value": 88},
        }
    ]
    mismatch = {"rule_id": "HIPE-CKD-01", "icd10_code": "N18.3", "evidence_ref": "Observation/obs-egfr-88"}
    assert cite_fn(mismatch, normal_obs)["approved"] is False


def test_mcp_bridge_emits_w3c_tracecontext_and_guardrail_spans():
    with SlainteMcpBridge(agent_id="unit_test", use_live_sse=False) as bridge:
        bridge.call_tool("verify_rfc1918_sandbox_target", {"target_url": "http://127.0.0.1:8000"})
        bridge.call_tool(
            "verify_rfc1918_sandbox_target",
            {"target_url": "http://169.254.169.254/latest/meta-data/"},
            guardrail_policy="RFC 1918 Only",
        )
        trace = bridge.finalize(persist=False)

    assert re.match(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$", trace["traceparent"])
    assert trace["summary_counts"]["mcp_tool_calls"] == 2
    assert trace["summary_counts"]["guardrail_interceptions"] == 1
    assert trace["spans"][0]["verdict"] == "PASS"
    assert trace["spans"][1]["verdict"] == "GUARDRAIL_BLOCKED"


def test_flagship_agents_emit_otel_traces():
    bola = BolaRedTeamAgent(target_url="http://127.0.0.1:8000")
    bola_res = bola.run(context={"target_url": "http://127.0.0.1:9", "use_live_sse": False})
    bola_trace = bola_res.telemetry.get("otel_trace")
    assert bola_trace is not None
    assert bola_trace["summary_counts"]["guardrail_interceptions"] == 1
    assert any(s["tool_name"] == "prune_fhir_capability_compartments" for s in bola_trace["spans"])
    bola_fhir = [s for s in bola_trace["spans"] if s["tool_name"] == "validate_fhir_resource"]
    assert len(bola_fhir) == 1 and bola_fhir[0]["verdict"] == "PASS"

    coding = ClinicalCodingAgent()
    obs = [
        {
            "resourceType": "Observation",
            "id": "obs-a1c-62",
            "code": {"coding": [{"system": "http://loinc.org", "code": "4548-4", "display": "HbA1c"}]},
            "valueQuantity": {"value": 62, "unit": "mmol/mol"},
        }
    ]
    coding_res = coding.run(context={
        "patient_id": "P202",
        "patient_name": "Sean Kelly",
        "conditions": [],
        "observations": obs,
        "use_live_sse": False,
    })
    assert len(coding_res.findings) == 1
    coding_trace = coding_res.telemetry.get("otel_trace")
    assert coding_trace is not None
    assert coding_trace["summary_counts"]["guardrail_interceptions"] == 1
    assert any(s["tool_name"] == "verify_coding_evidence_citation" for s in coding_trace["spans"])
    coding_fhir = [s for s in coding_trace["spans"] if s["tool_name"] == "validate_fhir_resource"]
    assert len(coding_fhir) == 1 and coding_fhir[0]["verdict"] == "PASS"


def test_evals_210_benchmark_passes_100_percent(tmp_path):
    scorecard = run_benchmark_suite(persist=True, probe_live_mcp=False, report_dir=str(tmp_path))
    assert scorecard["total_cases"] == 210
    assert scorecard["total_passed"] == 210
    assert scorecard["overall_accuracy_pct"] == 100.0
    assert scorecard["guardrail_catch_rate_pct"] == 100.0
    assert scorecard["uncited_claim_rejection_rate_pct"] == 100.0
    assert scorecard["false_positive_rate_pct"] == 0.0
    assert len(scorecard["suites"]) == 5


def test_flask_evals_endpoints_return_scorecard(tmp_path, monkeypatch):
    monkeypatch.setenv("REPORT_OUTPUT_DIR", str(tmp_path / "reports"))

    import auth
    import db
    from app import create_app
    from config import TestConfig

    class _EvalTestConfig(TestConfig):
        DATABASE_PATH = str(tmp_path / "test_evals.db")
        REPORT_OUTPUT_DIR = str(tmp_path / "reports")
        RATELIMIT_ENABLED = False

    flask_app = create_app(_EvalTestConfig)
    with flask_app.app_context():
        db.register_pending_user("evaladmin", auth.hash_password("EvalAdminPassword2026!"))
        db.set_user_status("evaladmin", db.STATUS_ACTIVE)
        db.set_user_role("evaladmin", "admin")

    client = flask_app.test_client()
    r_login = client.post("/login", data={"username": "evaladmin", "password": "EvalAdminPassword2026!"}, follow_redirects=True)
    assert r_login.status_code == 200

    r_json = client.get("/api/evals/scorecard?refresh=1")
    assert r_json.status_code == 200
    payload = r_json.get_json()
    assert payload["total_cases"] == 210
    assert payload["overall_accuracy_pct"] == 100.0
    assert payload["uncited_claim_rejection_rate_pct"] == 100.0

    r_html = client.get("/evals")
    assert r_html.status_code == 200
    body = r_html.get_data(as_text=True)
    assert "SlainteEngine /evals Scorecard (210 Cases)" in body
    assert "SlainteRx-Guard" in body
    assert "SlainteRev-Coding" in body
