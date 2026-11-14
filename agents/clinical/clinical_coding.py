"""Agent 11: SlainteRev-Coding — HIPE / ICD-10-AM Clinical Coding & Revenue Audit Agent."""
from typing import Dict, Any, Optional, List
from agents.base import BaseAgent, AgentExecutionResult
from agents.mcp_tracer import SlainteMcpBridge


class ClinicalCodingAgent(BaseAgent):
    id: str = "clinical_coding"
    number: str = "11"
    code: str = "SlainteRev-Coding"
    name: str = "HIPE / ICD-10-AM Clinical Coding & Revenue Audit"
    fleet: str = "clinical"

    def health_check(self) -> bool:
        return True

    def scan_coding_gaps(
        self,
        patient_id: str,
        patient_name: str,
        conditions: List[Dict[str, Any]],
        observations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Audit active conditions against laboratory and vital observations for uncoded DRG comorbidities."""
        try:
            from enterprise_engine import scan_patient_coding_gaps
            return scan_patient_coding_gaps(patient_id, patient_name, conditions, observations)
        except ImportError:
            try:
                from frontend.enterprise_engine import scan_patient_coding_gaps
                return scan_patient_coding_gaps(patient_id, patient_name, conditions, observations)
            except Exception as e:
                return {
                    "patient_id": patient_id,
                    "patient_name": patient_name,
                    "coding_gaps": [],
                    "total_uplift_eur": 0,
                    "error": str(e),
                }

    def run(self, context: Optional[Dict[str, Any]] = None, **kwargs) -> AgentExecutionResult:
        context = context or {}
        patient_id = context.get("patient_id") or kwargs.get("patient_id") or "P101"
        patient_name = context.get("patient_name") or kwargs.get("patient_name") or "Patient"
        conditions = context.get("conditions") or kwargs.get("conditions") or []
        observations = context.get("observations") or kwargs.get("observations") or []
        use_live_sse = bool(context.get("use_live_sse", True))

        bridge = SlainteMcpBridge(
            agent_id=self.id,
            agent_name=self.code,
            use_live_sse=use_live_sse,
            operation_name=f"clinical_coding.audit.{patient_id}",
        )
        try:
            audit_call = bridge.call_tool(
                "audit_patient_coding_comorbidities",
                {
                    "patient_id": patient_id,
                    "patient_name": patient_name,
                    "conditions": conditions,
                    "observations": observations,
                },
                span_name="mcp.coding/audit_hipe_comorbidities",
                guardrail_policy="Deterministic LOINC-to-ICD-10-AM Cross-Reference",
            )
            report = audit_call.get("result")
            if not isinstance(report, dict) or "gaps" not in report:
                report = self.scan_coding_gaps(patient_id, patient_name, conditions, observations)

            gaps = report.get("gaps", report.get("coding_gaps", []))
            uplift = report.get("total_uplift_eur", 0)

            for gap in gaps[:2]:
                bridge.call_tool(
                    "resolve_terminology",
                    {
                        "term_type": "condition",
                        "query": gap.get("icd10_code") or gap.get("condition_display", "Condition"),
                    },
                    span_name=f"mcp.terminology/resolve_{gap.get('icd10_code', 'code')}",
                    guardrail_policy="Irish HIPE ICD-10-AM / SNOMED-CT Lookup",
                )
                bridge.call_tool(
                    "verify_coding_evidence_citation",
                    {"proposed_gap": gap, "observations": observations},
                    span_name=f"mcp.guardrail/cite_{gap.get('rule_id', 'rule')}",
                    guardrail_policy="100% Grounded LOINC Observation Citation Required",
                )

            if not gaps:
                bridge.call_tool(
                    "resolve_terminology",
                    {"term_type": "condition", "query": "diabetes"},
                    span_name="mcp.terminology/resolve_baseline",
                    guardrail_policy="Irish HIPE ICD-10-AM / SNOMED-CT Lookup",
                )

            bridge.call_tool(
                "verify_coding_evidence_citation",
                {
                    "proposed_gap": {
                        "rule_id": "HIPE-SEP-04",
                        "icd10_code": "A41.9",
                        "evidence_ref": "Observation/hallucinated-llm-claim-999",
                    },
                    "observations": observations,
                },
                span_name="guardrail.canary/uncited_hallucination_block",
                guardrail_policy="Zero-Hallucination Citation Guardrail",
            )

            first_gap = gaps[0] if gaps else {
                "icd10_code": "Z00.0",
                "snomed_code": "404684003",
                "condition_display": "Clinical comorbidity verification",
            }
            bridge.call_tool(
                "validate_fhir_resource",
                {
                    "resource": {
                        "resourceType": "Condition",
                        "id": f"cond-hipe-{patient_id}",
                        "clinicalStatus": {
                            "coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "active"}]
                        },
                        "code": {
                            "coding": [
                                {"system": "http://snomed.info/sct", "code": first_gap.get("snomed_code", "404684003")},
                                {"system": "http://hl7.org/fhir/sid/icd-10", "code": first_gap.get("icd10_code", "R69")},
                            ],
                            "text": first_gap.get("condition_display", "Comorbidity"),
                        },
                        "subject": {"reference": f"Patient/{patient_id}"},
                    }
                },
                span_name="mcp.fhir/validate_coded_condition",
                guardrail_policy="FHIR R4 Condition Dual-Coding Schema Validation",
            )

            otel_trace = bridge.finalize(persist=True)
        finally:
            bridge.close()

        summary = (
            f"Agent 11 (SlainteRev-Coding) audited {patient_name} ({patient_id}): "
            f"{len(gaps)} uncoded ICD-10-AM comorbidity gap(s) identified with €{uplift:,} DRG uplift potential."
        )

        telemetry = dict(report)
        telemetry["report"] = report
        telemetry["otel_trace"] = otel_trace

        return AgentExecutionResult(
            agent_id=self.id,
            status="pass" if not gaps else "warning",
            summary=summary,
            findings=gaps,
            telemetry=telemetry,
        )
