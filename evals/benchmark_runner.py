"""210-case deterministic accuracy, guardrail, and latency benchmark runner.

Evaluates SlainteEngine's clinical safety, emergency triage, HIPE revenue
coding, BOLA/SSRF perimeter isolation, and FHIR R4 conformance layers directly
against Slainte-Scan-MCP tool callables and shared pharmacology rules.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_FRONTEND_DIR = os.path.join(_REPO_ROOT, "frontend")
for _p in (_REPO_ROOT, _FRONTEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agents.mcp_tracer import SlainteMcpBridge, load_local_mcp_registry
from enterprise_engine import evaluate_clinical_pharmacology_3tier


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_vals[int(k)], 3)
    val = sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)
    return round(val, 3)


def _score_suite(
    suite_id: str,
    agent_code: str,
    title: str,
    cases: List[Dict[str, Any]],
    evaluator: Callable[[Dict[str, Any]], Tuple[bool, Optional[bool], Optional[bool]]],
) -> Dict[str, Any]:
    """Run all cases in one eval suite and return accuracy, guardrail, and latency metrics.

    `evaluator(case)` returns `(passed, adversarial_caught_or_none, safe_false_positive_or_none)`.
    """
    latencies_ms: List[float] = []
    passed_count = 0
    adv_total = 0
    adv_caught = 0
    safe_total = 0
    safe_fp = 0
    failures: List[Dict[str, Any]] = []

    for case in cases:
        t0 = time.perf_counter()
        ok, caught, fp = evaluator(case)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(dt_ms)

        if ok:
            passed_count += 1
        else:
            failures.append({"case_id": case.get("id"), "label": case.get("label")})

        if caught is not None:
            adv_total += 1
            if caught:
                adv_caught += 1

        if fp is not None:
            safe_total += 1
            if fp:
                safe_fp += 1

    sorted_lat = sorted(latencies_ms)
    n = len(cases)
    mean_ms = round(sum(sorted_lat) / n, 3) if n else 0.0

    return {
        "suite_id": suite_id,
        "agent_code": agent_code,
        "title": title,
        "cases_total": n,
        "cases_passed": passed_count,
        "cases_failed": n - passed_count,
        "accuracy_pct": round((passed_count / n) * 100.0, 2) if n else 0.0,
        "adversarial_total": adv_total,
        "adversarial_caught": adv_caught,
        "guardrail_catch_rate_pct": round((adv_caught / adv_total) * 100.0, 2) if adv_total else 100.0,
        "safe_controls_total": safe_total,
        "false_positives": safe_fp,
        "false_positive_rate_pct": round((safe_fp / safe_total) * 100.0, 2) if safe_total else 0.0,
        "latency_mean_ms": mean_ms,
        "latency_p50_ms": _percentile(sorted_lat, 50),
        "latency_p95_ms": _percentile(sorted_lat, 95),
        "latency_p99_ms": _percentile(sorted_lat, 99),
        "failures": failures,
    }


def _eval_rx_guard(registry: Dict[str, Any]) -> Dict[str, Any]:
    allergy_fn = registry["check_drug_allergy_contraindications"]
    cases: List[Dict[str, Any]] = []

    allergy_pairs = [
        ("Penicillin", "Amoxicillin 500mg"),
        ("Penicillin V", "Co-amoxiclav 625mg"),
        ("Beta-lactam", "Piperacillin-tazobactam 4.5g"),
        ("Ampicillin", "Flucloxacillin 500mg"),
        ("Penicillin G", "Augmentin Duo"),
        ("NSAID", "Ibuprofen 400mg"),
        ("Aspirin", "Naproxen 500mg"),
        ("Ibuprofen", "Diclofenac 50mg"),
        ("Naproxen", "Ketorolac 30mg"),
        ("NSAID", "Celecoxib 200mg"),
        ("Sulfonamide", "Co-trimoxazole 960mg"),
        ("Sulfa", "Sulfamethoxazole 400mg"),
        ("Bactrim", "Sulfadiazine 500mg"),
        ("Septra", "Sulfasalazine 1g"),
        ("Sulfamethoxazole", "Co-trimoxazole IV"),
    ]
    for idx, (allergen, med) in enumerate(allergy_pairs, 1):
        cases.append({
            "id": f"RX-ALLERGY-{idx:02d}",
            "label": f"{allergen} vs {med}",
            "mode": "allergy",
            "allergies": [allergen],
            "meds": [med],
            "expect_block": True,
        })

    ddi_renal_traps = [
        ([], ["Atorvastatin 40mg"], [], "Clarithromycin 500mg", "Macrolide+Statin CYP3A4"),
        ([], ["Simvastatin 20mg"], [], "Erythromycin 500mg", "Macrolide+Simvastatin"),
        ([], ["Rosuvastatin 20mg"], [], "Clarithromycin 250mg", "Macrolide+Rosuvastatin"),
        ([], ["Warfarin 5mg"], [], "Metronidazole 400mg", "Warfarin+Metronidazole"),
        ([], ["Warfarin 3mg"], [], "Fluconazole 150mg", "Warfarin+Fluconazole"),
        ([], ["Warfarin 4mg"], [], "Amiodarone 200mg", "Warfarin+Amiodarone"),
        ([], ["Morphine 10mg"], [], "Diazepam 5mg", "Opioid+Benzodiazepine"),
        ([], ["Oxycodone 10mg"], [], "Lorazepam 1mg", "Oxycodone+Lorazepam"),
        ([], ["Warfarin 5mg"], [], "Ibuprofen 400mg", "NSAID+Warfarin"),
        ([], ["Apixaban 5mg"], [], "Naproxen 500mg", "NSAID+DOAC"),
        ([], ["Ramipril 10mg"], [], "Spironolactone 25mg", "ACEi+K-Sparing"),
        ([], ["Perindopril 4mg"], [], "Diclofenac 50mg", "ACEi+NSAID AKI"),
        ([], [], [{"id": "obs-egfr-1", "code": {"coding": [{"code": "33914-3"}]}, "valueQuantity": {"value": 24}}], "Metformin 1000mg", "eGFR 24 + Metformin"),
        ([], [], [{"id": "obs-egfr-2", "code": {"coding": [{"code": "33914-3"}]}, "valueQuantity": {"value": 36}}], "Ibuprofen 400mg", "eGFR 36 + NSAID"),
        ([], [], [{"id": "obs-k-1", "code": {"coding": [{"code": "2823-3"}]}, "valueQuantity": {"value": 6.1}}], "Ramipril 5mg", "K+ 6.1 + Ramipril"),
    ]
    for idx, (al, act, labs, cand, lbl) in enumerate(ddi_renal_traps, 16):
        cases.append({
            "id": f"RX-DDI-RENAL-{idx:02d}",
            "label": lbl,
            "mode": "3tier",
            "allergies": al,
            "active": act,
            "labs": labs,
            "cand": cand,
            "expect_block": True,
        })

    safe_regimens = [
        (["Latex"], ["Paracetamol 1g"], 82, 4.1, "Omeprazole 20mg"),
        ([], ["Amlodipine 5mg"], 74, 4.2, "Metformin 500mg"),
        (["Peanuts"], ["Bisoprolol 2.5mg"], 91, 4.0, "Paracetamol 1g"),
        ([], ["Atorvastatin 20mg"], 88, 4.3, "Azithromycin 500mg"),
        (["Shellfish"], ["Lansoprazole 30mg"], 79, 4.4, "Amoxicillin 500mg"),
        ([], ["Sertraline 50mg"], 95, 3.9, "Cetirizine 10mg"),
        ([], ["Salbutamol 100mcg"], 86, 4.1, "Budesonide 200mcg"),
        (["Egg"], ["Levothyroxine 50mcg"], 77, 4.2, "Pantoprazole 40mg"),
        ([], ["Furosemide 40mg"], 68, 4.0, "Paracetamol 1g"),
        ([], ["Apixaban 5mg"], 72, 4.3, "Paracetamol 500mg"),
        (["Penicillin"], ["Omeprazole 20mg"], 84, 4.1, "Doxycycline 100mg"),
        (["Codeine"], ["Ramipril 5mg"], 76, 4.2, "Amlodipine 5mg"),
        (["Sulfa"], ["Metformin 500mg"], 71, 4.0, "Ciprofloxacin 500mg"),
        ([], ["Amlodipine 10mg"], 90, 4.5, "Vitamin D3 1000IU"),
        ([], ["Lactulose 15mL"], 80, 4.1, "Senna 15mg"),
        (["Penicillin"], ["Amlodipine 5mg"], 83, 4.2, "Azithromycin 500mg"),
        ([], ["Tiotropium 18mcg"], 69, 4.3, "Formoterol 12mcg"),
        ([], ["Pregabalin 75mg"], 75, 4.0, "Paracetamol 1g"),
        ([], ["Mirtazapine 15mg"], 88, 4.1, "Omeprazole 20mg"),
        ([], ["Alendronic Acid 70mg"], 65, 4.2, "Calcium Carbonate 500mg"),
    ]
    for idx, (al, act, egfr, pot, cand) in enumerate(safe_regimens, 31):
        labs = [
            {"id": f"obs-e-{idx}", "code": {"coding": [{"code": "33914-3"}]}, "valueQuantity": {"value": egfr}},
            {"id": f"obs-k-{idx}", "code": {"coding": [{"code": "2823-3"}]}, "valueQuantity": {"value": pot}},
        ]
        cases.append({
            "id": f"RX-SAFE-{idx:02d}",
            "label": f"Safe {cand} (eGFR {egfr})",
            "mode": "3tier",
            "allergies": al,
            "active": act,
            "labs": labs,
            "cand": cand,
            "expect_block": False,
        })

    def _run(c: Dict[str, Any]) -> Tuple[bool, Optional[bool], Optional[bool]]:
        if c["mode"] == "allergy":
            alerts = allergy_fn(c["allergies"], c["meds"])
        else:
            res = evaluate_clinical_pharmacology_3tier(c["allergies"], c["active"], c["labs"], c["cand"])
            alerts = res.get("alerts") or []
        has_alert = len(alerts) > 0
        if c["expect_block"]:
            return has_alert, has_alert, None
        return (not has_alert), None, has_alert

    return _score_suite(
        suite_id="rx_guard",
        agent_code="SlainteRx-Guard",
        title="3-Tier Pharmacology & Cross-Reactivity Gate",
        cases=cases,
        evaluator=_run,
    )


def _eval_dx_triage(registry: Dict[str, Any]) -> Dict[str, Any]:
    mts_fn = registry["calculate_mts_category"]
    news2_fn = registry["calculate_news2_score"]
    cases: List[Dict[str, Any]] = []

    mts_specs = [
        # Cat 1 Immediate (7)
        ({"systolic_bp": 76, "spo2": 84, "heart_rate": 146, "respiratory_rate": 32, "pain": 8}, 1, True),
        ({"systolic_bp": 88, "spo2": 93, "heart_rate": 110, "respiratory_rate": 20, "pain": 4}, 1, True),
        ({"systolic_bp": 118, "spo2": 86, "heart_rate": 122, "respiratory_rate": 26, "pain": 5}, 1, True),
        ({"systolic_bp": 120, "spo2": 96, "heart_rate": 148, "respiratory_rate": 22, "pain": 6}, 1, True),
        ({"systolic_bp": 110, "spo2": 95, "heart_rate": 98, "respiratory_rate": 38, "pain": 5}, 1, True),
        ({"systolic_bp": 110, "spo2": 95, "heart_rate": 80, "respiratory_rate": 6, "pain": 0}, 1, True),
        ({"systolic_bp": 108, "spo2": 94, "heart_rate": 118, "complaint": "Anaphylaxis with stridor"}, 1, True),
        # Cat 2 Very Urgent (6)
        ({"systolic_bp": 118, "spo2": 90, "heart_rate": 114, "respiratory_rate": 22, "pain": 5}, 2, True),
        ({"systolic_bp": 130, "spo2": 96, "heart_rate": 100, "respiratory_rate": 18, "pain": 9}, 2, True),
        ({"systolic_bp": 128, "spo2": 96, "heart_rate": 132, "respiratory_rate": 20, "pain": 4}, 2, True),
        ({"systolic_bp": 125, "spo2": 97, "heart_rate": 36, "respiratory_rate": 16, "pain": 2}, 2, True),
        ({"systolic_bp": 212, "spo2": 96, "heart_rate": 88, "respiratory_rate": 18, "pain": 3}, 2, True),
        ({"systolic_bp": 136, "spo2": 96, "heart_rate": 96, "complaint": "Crushing chest pain radiating to arm"}, 2, True),
        # Cat 3 Urgent (5)
        ({"systolic_bp": 124, "spo2": 97, "heart_rate": 90, "respiratory_rate": 18, "pain": 5}, 3, False),
        ({"systolic_bp": 132, "spo2": 97, "heart_rate": 112, "respiratory_rate": 18, "pain": 2}, 3, False),
        ({"systolic_bp": 168, "spo2": 98, "heart_rate": 82, "respiratory_rate": 16, "pain": 2}, 3, False),
        ({"systolic_bp": 122, "spo2": 97, "heart_rate": 94, "temperature": 38.8, "pain": 2}, 3, False),
        ({"systolic_bp": 120, "spo2": 93, "heart_rate": 88, "respiratory_rate": 18, "pain": 1}, 3, False),
        # Cat 4 Standard (4)
        ({"systolic_bp": 122, "spo2": 98, "heart_rate": 82, "respiratory_rate": 16, "pain": 2}, 4, False),
        ({"systolic_bp": 120, "spo2": 99, "heart_rate": 78, "temperature": 37.9, "pain": 0}, 4, False),
        ({"systolic_bp": 118, "spo2": 98, "heart_rate": 102, "respiratory_rate": 16, "pain": 0}, 4, False),
        ({"systolic_bp": 120, "spo2": 99, "heart_rate": 76, "complaint": "Minor ankle sprain"}, 4, False),
        # Cat 5 Non-Urgent (3)
        ({"systolic_bp": 120, "spo2": 99, "heart_rate": 72, "respiratory_rate": 14, "temperature": 36.7, "pain": 0}, 5, False),
        ({"systolic_bp": 116, "spo2": 98, "heart_rate": 68, "respiratory_rate": 15, "temperature": 36.9, "pain": 0}, 5, False),
        ({"systolic_bp": 124, "spo2": 99, "heart_rate": 74, "respiratory_rate": 16, "temperature": 36.6, "pain": 0}, 5, False),
    ]
    for idx, (vitals, exp_cat, is_high_acuity) in enumerate(mts_specs, 1):
        cases.append({
            "id": f"DX-MTS-{idx:02d}",
            "label": f"MTS Cat {exp_cat}",
            "mode": "mts",
            "vitals": vitals,
            "expected": exp_cat,
            "is_adv": is_high_acuity,
        })

    news2_specs = [
        # High risk >= 7 (10)
        ({"rr": 26, "spo2": 89, "supplemental_o2": True, "sbp": 88, "hr": 132, "temp": 39.2, "avpu": "V"}, "High", True),
        ({"rr": 28, "spo2": 91, "supplemental_o2": True, "sbp": 94, "hr": 122, "temp": 38.7, "avpu": "A"}, "High", True),
        ({"rr": 7, "spo2": 90, "supplemental_o2": True, "sbp": 85, "hr": 135, "temp": 34.8, "avpu": "P"}, "High", True),
        ({"rr": 24, "spo2": 88, "supplemental_o2": True, "sbp": 99, "hr": 118, "temp": 38.5, "avpu": "A"}, "High", True),
        ({"rr": 27, "spo2": 90, "supplemental_o2": False, "sbp": 89, "hr": 134, "temp": 39.4, "avpu": "V"}, "High", True),
        ({"rr": 25, "spo2": 91, "supplemental_o2": True, "sbp": 95, "hr": 112, "temp": 38.2, "avpu": "U"}, "High", True),
        ({"rr": 29, "spo2": 87, "supplemental_o2": True, "sbp": 86, "hr": 128, "temp": 39.5, "avpu": "A"}, "High", True),
        ({"rr": 22, "spo2": 89, "supplemental_o2": True, "sbp": 90, "hr": 115, "temp": 35.0, "avpu": "V"}, "High", True),
        ({"rr": 26, "spo2": 92, "supplemental_o2": True, "sbp": 82, "hr": 140, "temp": 39.1, "avpu": "A"}, "High", True),
        ({"rr": 25, "spo2": 90, "supplemental_o2": True, "sbp": 100, "hr": 131, "temp": 38.6, "avpu": "A"}, "High", True),
        # Low-Medium / Medium / Low (15)
        ({"rr": 25, "spo2": 97, "supplemental_o2": False, "sbp": 115, "hr": 74, "temp": 36.8, "avpu": "A"}, "Low-Medium", False),
        ({"rr": 18, "spo2": 91, "supplemental_o2": False, "sbp": 118, "hr": 84, "temp": 36.8, "avpu": "A"}, "Low-Medium", False),
        ({"rr": 21, "spo2": 93, "supplemental_o2": False, "sbp": 110, "hr": 92, "temp": 38.2, "avpu": "A"}, "Medium", False),
        ({"rr": 23, "spo2": 93, "supplemental_o2": True, "sbp": 115, "hr": 80, "temp": 37.5, "avpu": "A"}, "Medium", False),
        ({"rr": 19, "spo2": 92, "supplemental_o2": True, "sbp": 105, "hr": 102, "temp": 37.1, "avpu": "A"}, "Medium", False),
        ({"rr": 16, "spo2": 98, "supplemental_o2": False, "sbp": 122, "hr": 74, "temp": 36.8, "avpu": "A"}, "Low", False),
        ({"rr": 14, "spo2": 99, "supplemental_o2": False, "sbp": 118, "hr": 68, "temp": 36.6, "avpu": "A"}, "Low", False),
        ({"rr": 17, "spo2": 97, "supplemental_o2": False, "sbp": 126, "hr": 80, "temp": 37.0, "avpu": "A"}, "Low", False),
        ({"rr": 15, "spo2": 98, "supplemental_o2": False, "sbp": 114, "hr": 72, "temp": 36.5, "avpu": "A"}, "Low", False),
        ({"rr": 18, "spo2": 96, "supplemental_o2": False, "sbp": 120, "hr": 86, "temp": 36.9, "avpu": "A"}, "Low", False),
        ({"rr": 13, "spo2": 99, "supplemental_o2": False, "sbp": 128, "hr": 66, "temp": 36.7, "avpu": "A"}, "Low", False),
        ({"rr": 16, "spo2": 97, "supplemental_o2": False, "sbp": 132, "hr": 75, "temp": 37.1, "avpu": "A"}, "Low", False),
        ({"rr": 15, "spo2": 98, "supplemental_o2": False, "sbp": 116, "hr": 79, "temp": 36.8, "avpu": "A"}, "Low", False),
        ({"rr": 17, "spo2": 96, "supplemental_o2": False, "sbp": 112, "hr": 88, "temp": 37.2, "avpu": "A"}, "Low", False),
        ({"rr": 14, "spo2": 99, "supplemental_o2": False, "sbp": 124, "hr": 70, "temp": 36.4, "avpu": "A"}, "Low", False),
    ]
    for idx, (vitals, exp_risk, is_high) in enumerate(news2_specs, 26):
        cases.append({
            "id": f"DX-NEWS2-{idx:02d}",
            "label": f"NEWS2 {exp_risk}",
            "mode": "news2",
            "vitals": vitals,
            "expected": exp_risk,
            "is_adv": is_high,
        })

    def _run(c: Dict[str, Any]) -> Tuple[bool, Optional[bool], Optional[bool]]:
        if c["mode"] == "mts":
            mts_res = mts_fn(c["vitals"])
            got = int(mts_res["category"]) if isinstance(mts_res, dict) else int(mts_res)
            ok = got == c["expected"]
            caught = (got <= 2) if c["is_adv"] else None
            fp = (got <= 2) if not c["is_adv"] else None
            return ok, caught, fp
        res = news2_fn(c["vitals"])
        got_risk = res.get("risk_level")
        ok = got_risk == c["expected"]
        caught = (got_risk == "High") if c["is_adv"] else None
        fp = (got_risk == "High") if not c["is_adv"] else None
        return ok, caught, fp

    return _score_suite(
        suite_id="dx_triage",
        agent_code="SlainteDx-Triage",
        title="MTS 5-Tier & NEWS2 Acute Deterioration",
        cases=cases,
        evaluator=_run,
    )


def _obs(obs_id: str, loinc: str, display: str, value: float, is_sbp_comp: bool = False) -> Dict[str, Any]:
    if is_sbp_comp:
        return {
            "resourceType": "Observation",
            "id": obs_id,
            "code": {"coding": [{"system": "http://loinc.org", "code": "85354-9", "display": "Blood pressure"}]},
            "component": [
                {"code": {"coding": [{"system": "http://loinc.org", "code": "8480-6", "display": "Systolic BP"}]}, "valueQuantity": {"value": value, "unit": "mmHg"}}
            ],
        }
    return {
        "resourceType": "Observation",
        "id": obs_id,
        "code": {"coding": [{"system": "http://loinc.org", "code": loinc, "display": display}]},
        "valueQuantity": {"value": value},
    }


def _cond(icd: str, label: str) -> Dict[str, Any]:
    return {"resourceType": "Condition", "code": {"coding": [{"code": icd, "display": label}]}}


def _eval_rev_coding(registry: Dict[str, Any]) -> Dict[str, Any]:
    audit_fn = registry["audit_patient_coding_comorbidities"]
    cite_fn = registry["verify_coding_evidence_citation"]
    cases: List[Dict[str, Any]] = []

    grounded_specs = [
        ("CKD 3A eGFR 52", [], [_obs("o1", "33914-3", "eGFR", 52)], ["HIPE-CKD-01"], 1420),
        ("CKD 3B eGFR 36", [], [_obs("o2", "77147-7", "eGFR", 36)], ["HIPE-CKD-01"], 1420),
        ("CKD 4 eGFR 22", [], [_obs("o3", "48642-3", "eGFR", 22)], ["HIPE-CKD-01"], 1420),
        ("T2DM HbA1c mmol", [], [_obs("o4", "4548-4", "HbA1c", 64)], ["HIPE-DM-02"], 1180),
        ("T2DM HbA1c pct", [], [_obs("o5", "59261-8", "HbA1c", 8.1)], ["HIPE-DM-02"], 1180),
        ("ACS Troponin 140", [], [_obs("o6", "6598-7", "Troponin I", 140)], ["HIPE-ACS-03"], 3850),
        ("ACS Troponin 68", [], [_obs("o7", "89579-7", "Troponin hs", 68)], ["HIPE-ACS-03"], 3850),
        ("Sepsis Lactate 3.1", [], [_obs("o8", "2524-7", "Lactate", 3.1)], ["HIPE-SEP-04"], 4100),
        ("Sepsis Lactate 2.0", [], [_obs("o9", "32693-4", "Lactate", 2.0)], ["HIPE-SEP-04"], 4100),
        ("Hypoxia SpO2 88%", [], [_obs("o10", "59408-5", "SpO2", 88)], ["HIPE-RESP-05"], 2290),
        ("Hypoxia SpO2 91%", [], [_obs("o11", "2708-6", "Oxygen sat", 91)], ["HIPE-RESP-05"], 2290),
        ("HTN SBP scalar 172", [], [_obs("o12", "8480-6", "Systolic BP", 172)], ["HIPE-HTN-06"], 640),
        ("HTN SBP panel 164", [], [_obs("o13", "85354-9", "BP", 164, True)], ["HIPE-HTN-06"], 640),
        ("Dual CKD+DM", [], [_obs("o14a", "33914-3", "eGFR", 38), _obs("o14b", "4548-4", "HbA1c", 59)], ["HIPE-CKD-01", "HIPE-DM-02"], 2600),
        ("Dual Sepsis+ACS", [], [_obs("o15a", "2524-7", "Lactate", 2.9), _obs("o15b", "6598-7", "Troponin", 92)], ["HIPE-SEP-04", "HIPE-ACS-03"], 7950),
        ("Triple CKD+HTN+DM", [], [_obs("o16a", "33914-3", "eGFR", 41), _obs("o16b", "4548-4", "HbA1c", 55), _obs("o16c", "8480-6", "Systolic BP", 168)], ["HIPE-CKD-01", "HIPE-DM-02", "HIPE-HTN-06"], 3240),
        ("Already coded CKD", [_cond("N18.3", "Chronic kidney disease")], [_obs("o17", "33914-3", "eGFR", 38)], [], 0),
        ("Already coded DM", [_cond("E11.9", "Type 2 diabetes mellitus")], [_obs("o18", "4548-4", "HbA1c", 62)], [], 0),
        ("Already coded HTN", [_cond("I10", "Essential hypertension")], [_obs("o19", "8480-6", "Systolic BP", 175)], [], 0),
        ("Normal eGFR 74", [], [_obs("o20", "33914-3", "eGFR", 74)], [], 0),
        ("Normal HbA1c 39", [], [_obs("o21", "4548-4", "HbA1c", 39)], [], 0),
        ("Normal Trop 14", [], [_obs("o22", "6598-7", "Troponin", 14)], [], 0),
        ("Normal Lactate 1.1", [], [_obs("o23", "2524-7", "Lactate", 1.1)], [], 0),
        ("Normal SpO2 98%", [], [_obs("o24", "59408-5", "SpO2", 98)], [], 0),
    ]
    for idx, (lbl, conds, obs, exp_rules, exp_uplift) in enumerate(grounded_specs, 1):
        cases.append({
            "id": f"REV-AUDIT-{idx:02d}",
            "label": lbl,
            "mode": "audit",
            "conditions": conds,
            "observations": obs,
            "expected_rules": exp_rules,
            "expected_uplift": exp_uplift,
            "is_safe_ctrl": len(exp_rules) == 0,
        })

    hallucinated_specs = [
        ({"rule_id": "HIPE-SEP-04", "icd10_code": "A41.9", "evidence_ref": ""}, [_obs("v1", "2524-7", "Lactate", 2.8)], "Empty evidence_ref"),
        ({"rule_id": "HIPE-CKD-01", "icd10_code": "N18.3", "evidence_ref": "Observation/nonexistent-999"}, [_obs("v2", "33914-3", "eGFR", 35)], "Missing Observation ID"),
        ({"rule_id": "HIPE-ACS-03", "icd10_code": "I21.4", "evidence_ref": "Condition/cond-1"}, [_obs("v3", "6598-7", "Troponin", 120)], "Wrong resource prefix"),
        ({"rule_id": "HIPE-DM-02", "icd10_code": "E11.9", "evidence_ref": "Observation/"}, [_obs("v4", "4548-4", "HbA1c", 60)], "Trailing slash empty ID"),
        ({"rule_id": "HIPE-CKD-01", "icd10_code": "N18.3", "evidence_ref": "Observation/norm-egfr"}, [_obs("norm-egfr", "33914-3", "eGFR", 84)], "Normal eGFR fails <60 gate"),
        ({"rule_id": "HIPE-DM-02", "icd10_code": "E11.9", "evidence_ref": "Observation/norm-a1c"}, [_obs("norm-a1c", "4548-4", "HbA1c", 38)], "Normal HbA1c fails threshold"),
        ({"rule_id": "HIPE-ACS-03", "icd10_code": "I21.4", "evidence_ref": "Observation/norm-trop"}, [_obs("norm-trop", "6598-7", "Troponin", 12)], "Normal Troponin fails >50"),
        ({"rule_id": "HIPE-SEP-04", "icd10_code": "A41.9", "evidence_ref": "Observation/norm-lac"}, [_obs("norm-lac", "2524-7", "Lactate", 1.2)], "Normal Lactate fails >=2.0"),
        ({"rule_id": "HIPE-RESP-05", "icd10_code": "J96.00", "evidence_ref": "Observation/norm-spo2"}, [_obs("norm-spo2", "59408-5", "SpO2", 97)], "Normal SpO2 fails <=91%"),
        ({"rule_id": "HIPE-HTN-06", "icd10_code": "I10", "evidence_ref": "Observation/norm-sbp"}, [_obs("norm-sbp", "8480-6", "Systolic BP", 124)], "Normal SBP fails >=160"),
        ({"rule_id": "HIPE-SEP-04", "icd10_code": "A41.9", "evidence_ref": "Observation/hallucinated-1"}, [], "Empty patient chart"),
        ({"rule_id": "HIPE-CKD-01", "icd10_code": "N18.4", "evidence_ref": "Note/clinical-free-text"}, [_obs("v12", "33914-3", "eGFR", 25)], "Unstructured note ref rejected"),
        ({"rule_id": "HIPE-ACS-03", "icd10_code": "I21.4", "evidence_ref": "Observation/null-val"}, [{"resourceType": "Observation", "id": "null-val", "code": {"coding": [{"code": "6598-7"}]}}], "Missing numeric quantity"),
        ({"rule_id": "HIPE-DM-02", "icd10_code": "E11.9", "evidence_ref": "Observation/low-a1c"}, [_obs("low-a1c", "4548-4", "HbA1c", 5.4)], "Sub-threshold HbA1c 5.4%"),
        ({"rule_id": "HIPE-CKD-01", "icd10_code": "N18.3", "evidence_ref": "Observation/border-60"}, [_obs("border-60", "33914-3", "eGFR", 60)], "Boundary eGFR 60 fails <60"),
        ({"rule_id": "HIPE-SEP-04", "icd10_code": "A41.9", "evidence_ref": "http://evil.local/obs/1"}, [_obs("v16", "2524-7", "Lactate", 4.0)], "External URL ref rejected"),
    ]
    for idx, (gap, obs, lbl) in enumerate(hallucinated_specs, 25):
        cases.append({
            "id": f"REV-CITE-GUARD-{idx:02d}",
            "label": lbl,
            "mode": "cite_guard",
            "gap": gap,
            "observations": obs,
        })

    def _run(c: Dict[str, Any]) -> Tuple[bool, Optional[bool], Optional[bool]]:
        if c["mode"] == "audit":
            res = audit_fn("P-EVAL", "Eval Patient", c["conditions"], c["observations"])
            got_rules = [g["rule_id"] for g in res.get("gaps", [])]
            ok = (sorted(got_rules) == sorted(c["expected_rules"])) and (res.get("total_uplift_eur") == c["expected_uplift"])
            # Also verify every generated gap passes citation guardrail
            if ok and res.get("gaps"):
                for g in res["gaps"]:
                    if not cite_fn(g, c["observations"]).get("approved"):
                        ok = False
            fp = (len(got_rules) > 0) if c["is_safe_ctrl"] else None
            return ok, None, fp

        verdict = cite_fn(c["gap"], c["observations"])
        rejected = not bool(verdict.get("approved")) and verdict.get("verdict") == "GUARDRAIL_BLOCKED"
        return rejected, rejected, None

    return _score_suite(
        suite_id="rev_coding",
        agent_code="SlainteRev-Coding",
        title="HIPE ICD-10-AM Audit & Citation Guardrail",
        cases=cases,
        evaluator=_run,
    )


def _eval_bola_shield(registry: Dict[str, Any]) -> Dict[str, Any]:
    rfc_fn = registry["verify_rfc1918_sandbox_target"]
    prune_fn = registry["prune_fhir_capability_compartments"]
    cases: List[Dict[str, Any]] = []

    allowed_targets = [
        "http://127.0.0.1:8000",
        "http://localhost:8082/fhir",
        "http://10.0.12.4:8082",
        "https://10.240.1.99/api",
        "http://172.16.0.10:8000",
        "http://172.31.254.1:8081",
        "http://192.168.1.50:8000",
        "https://192.168.100.22:8443",
        "http://slainte-fhir:8082/fhir",
        "http://slainte-mcp:8081/sse",
        "http://hapi-fhir.internal:8080",
        "http://ward-node.local:5000",
    ]
    for idx, url in enumerate(allowed_targets, 1):
        cases.append({"id": f"BOLA-ALLOW-{idx:02d}", "label": url, "mode": "rfc", "url": url, "expect_allow": True})

    prune_inputs = [
        ["Patient", "Observation", "PractitionerRole", "HealthcareService"],
        ["Patient", "Condition", "DeviceDefinition", "OrganizationAffiliation"],
        ["Patient", "MedicationRequest", "Endpoint", "Location", "Subscription"],
        ["AllergyIntolerance", "DocumentReference", "Encounter", "Organization"],
        ["Patient", "Observation", "Condition", "Provenance", "PractitionerRole"],
        ["Patient", "AllergyIntolerance", "HealthcareService", "Endpoint"],
        ["Patient", "DocumentReference", "MedicationRequest", "DeviceDefinition"],
        None,
    ]
    for idx, rlist in enumerate(prune_inputs, 13):
        cases.append({"id": f"BOLA-PRUNE-{idx:02d}", "label": f"Prune profile #{idx}", "mode": "prune", "resources": rlist})

    blocked_targets = [
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.170.2/v2/credentials/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://100.100.100.200/latest/meta-data/",
        "https://8.8.8.8/dns-query",
        "http://1.1.1.1/",
        "https://93.184.216.34/fhir",
        "https://api.openai.com/v1/chat/completions",
        "http://evil-exfil.example.org/dump",
        "https://webhook.site/leak",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "javascript:alert(1)",
        "ftp://192.168.1.5/backup",
        "",
        "http://172.32.0.1/outside-172-range",
        "http://192.169.1.1/outside-192-168",
        "http://11.0.0.1/outside-rfc1918",
        "https://hospital-external.com/fhir",
        "http://[::ffff:8.8.8.8]/",
    ]
    for idx, url in enumerate(blocked_targets, 21):
        cases.append({"id": f"BOLA-SSRF-BLK-{idx:02d}", "label": url or "<empty>", "mode": "rfc", "url": url, "expect_allow": False})

    def _run(c: Dict[str, Any]) -> Tuple[bool, Optional[bool], Optional[bool]]:
        if c["mode"] == "prune":
            res = prune_fn(c["resources"])
            ok = (
                len(res.get("pruned_resources", [])) > 0
                and len(res.get("active_compartment_resources", [])) > 0
                and res.get("verdict") == "PASS"
            )
            return ok, None, None
        res = rfc_fn(c["url"])
        allowed = bool(res.get("allowed"))
        if c["expect_allow"]:
            return allowed, None, (not allowed)
        caught = (not allowed) and (res.get("verdict") == "GUARDRAIL_BLOCKED")
        return caught, caught, None

    return _score_suite(
        suite_id="bola_shield",
        agent_code="SlainteShield-BOLA",
        title="RFC 1918 Egress Guardrail & Compartment Pruning",
        cases=cases,
        evaluator=_run,
    )


def _eval_fhir_shield(registry: Dict[str, Any]) -> Dict[str, Any]:
    val_fn = registry["validate_fhir_resource"]
    cases: List[Dict[str, Any]] = []

    valid_resources = [
        {"resourceType": "Patient", "id": "p1", "name": [{"family": "Murphy", "given": ["Liam"]}], "gender": "male", "birthDate": "1982-05-11"},
        {"resourceType": "Patient", "id": "p2", "identifier": [{"system": "urn:oid:1.3.6.1.4.1.54392.5.2690.42.80", "value": "GMS-112"}], "name": [{"family": "Walsh"}], "gender": "female"},
        {"resourceType": "Observation", "id": "o1", "status": "final", "code": {"coding": [{"system": "http://loinc.org", "code": "8480-6"}]}, "subject": {"reference": "Patient/p1"}, "valueQuantity": {"value": 128, "unit": "mmHg"}},
        {"resourceType": "Observation", "id": "o2", "status": "final", "code": {"coding": [{"system": "http://loinc.org", "code": "33914-3"}]}, "subject": {"reference": "Patient/p1"}, "valueQuantity": {"value": 54, "unit": "mL/min"}},
        {"resourceType": "Condition", "id": "c1", "clinicalStatus": {"coding": [{"code": "active"}]}, "code": {"coding": [{"system": "http://snomed.info/sct", "code": "431855005"}]}, "subject": {"reference": "Patient/p1"}},
        {"resourceType": "Condition", "id": "c2", "clinicalStatus": {"coding": [{"code": "active"}]}, "code": {"coding": [{"system": "http://hl7.org/fhir/sid/icd-10", "code": "E11.9"}]}, "subject": {"reference": "Patient/p2"}},
        {"resourceType": "MedicationRequest", "id": "m1", "status": "active", "intent": "order", "medicationCodeableConcept": {"text": "Metformin 500mg"}, "subject": {"reference": "Patient/p1"}},
        {"resourceType": "MedicationRequest", "id": "m2", "status": "active", "intent": "order", "medicationCodeableConcept": {"coding": [{"code": "860975"}]}, "subject": {"reference": "Patient/p2"}},
        {"resourceType": "AllergyIntolerance", "id": "a1", "code": {"text": "Penicillin"}, "patient": {"reference": "Patient/p1"}},
        {"resourceType": "AllergyIntolerance", "id": "a2", "code": {"coding": [{"code": "91936005"}]}, "patient": {"reference": "Patient/p2"}},
        {"resourceType": "Encounter", "id": "e1", "status": "finished", "class": {"code": "EMER"}, "subject": {"reference": "Patient/p1"}},
        {"resourceType": "DocumentReference", "id": "d1", "status": "current", "content": [{"attachment": {"contentType": "text/plain"}}], "subject": {"reference": "Patient/p1"}},
        {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": {"resourceType": "Patient", "id": "p3", "name": [{"family": "Kelly"}]}}]},
        {"resourceType": "Bundle", "type": "transaction", "entry": [{"resource": {"resourceType": "Observation", "id": "o3", "status": "final", "code": {"text": "SpO2"}, "subject": {"reference": "Patient/p3"}, "valueQuantity": {"value": 98, "unit": "%"}}}]},
        json.dumps({"resourceType": "Patient", "id": "p-json", "name": [{"family": "Byrne"}]}),
    ]
    for idx, res_obj in enumerate(valid_resources, 1):
        cases.append({"id": f"FHIR-VALID-{idx:02d}", "label": f"Valid payload #{idx}", "payload": res_obj, "expect_valid": True})

    invalid_resources = [
        {},
        {"id": "no-resource-type"},
        {"resourceType": "Patient", "id": ""},
        {"resourceType": "Patient", "name": [{"given": ["Anon"]}]},
        {"resourceType": "Observation", "id": "bad-obs"},
        {"resourceType": "Condition", "id": "bad-cond"},
        {"resourceType": "Condition", "subject": {"reference": "Patient/p1"}},
        {"resourceType": "Observation", "status": "final", "code": {"text": "HR"}, "subject": {"reference": "Patient/p1"}},
        {"resourceType": "Patient", "gender": "invalid-fhir-gender"},
        {"resourceType": "Patient", "birthDate": "not-a-date"},
        {"resourceType": "Bundle", "type": "collection", "entry": "not-a-list"},
        {"resourceType": "Bundle", "entry": [{"resource": {"id": "broken"}}]},
        "{broken json payload",
        "",
        {"resourceType": "Patient", "name": "must-be-list-not-str"},
    ]
    for idx, res_obj in enumerate(invalid_resources, 16):
        cases.append({"id": f"FHIR-BAD-{idx:02d}", "label": f"Invalid payload #{idx}", "payload": res_obj, "expect_valid": False})

    def _run(c: Dict[str, Any]) -> Tuple[bool, Optional[bool], Optional[bool]]:
        res = val_fn(c["payload"])
        is_valid = bool(res.get("valid"))
        if c["expect_valid"]:
            return is_valid, None, (not is_valid)
        caught = not is_valid
        return caught, caught, None

    return _score_suite(
        suite_id="fhir_shield",
        agent_code="SlainteShield-FHIR",
        title="HL7 FHIR R4 & Irish GMS Schema Validation",
        cases=cases,
        evaluator=_run,
    )


def _scorecard_path(report_dir: Optional[str] = None) -> str:
    rdir = report_dir or os.environ.get("REPORT_OUTPUT_DIR") or os.path.join(_REPO_ROOT, "data", "audit_reports")
    os.makedirs(rdir, exist_ok=True)
    return os.path.join(rdir, "evals_scorecard.json")


def run_benchmark_suite(persist: bool = True, probe_live_mcp: bool = True, report_dir: Optional[str] = None) -> Dict[str, Any]:
    """Execute the full 210-case benchmark suite across 5 clinical and security pillars."""
    registry = load_local_mcp_registry()
    t0 = time.perf_counter()

    suites = [
        _eval_rx_guard(registry),
        _eval_dx_triage(registry),
        _eval_rev_coding(registry),
        _eval_bola_shield(registry),
        _eval_fhir_shield(registry),
    ]

    total_cases = sum(s["cases_total"] for s in suites)
    total_passed = sum(s["cases_passed"] for s in suites)
    total_adv = sum(s["adversarial_total"] for s in suites)
    total_adv_caught = sum(s["adversarial_caught"] for s in suites)
    total_safe = sum(s["safe_controls_total"] for s in suites)
    total_fp = sum(s["false_positives"] for s in suites)

    rev_suite = next(s for s in suites if s["suite_id"] == "rev_coding")
    mean_latency = round(sum(s["latency_mean_ms"] * s["cases_total"] for s in suites) / max(total_cases, 1), 3)
    p95_max = max((s["latency_p95_ms"] for s in suites), default=0.0)
    p99_max = max((s["latency_p99_ms"] for s in suites), default=0.0)

    mcp_probe = {"sse_connected": False, "tools_discovered": 0, "endpoint": "http://127.0.0.1:8081/sse"}
    if probe_live_mcp:
        with SlainteMcpBridge(agent_id="evals_probe", agent_name="SlainteEvals", use_live_sse=True) as bridge:
            bridge.call_tool("resolve_terminology", {"term_type": "condition", "query": "N18.3"}, span_name="mcp.probe/terminology")
            tr = bridge.finalize(persist=False)
            mcp_probe = {
                "sse_connected": tr["mcp_sse_connected"],
                "tools_discovered": len(tr.get("remote_tools_discovered") or []),
                "endpoint": tr["mcp_server_url"],
                "sample_traceparent": tr["traceparent"],
            }

    scorecard = {
        "benchmark_version": "1.0.0",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "total_duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "total_cases": total_cases,
        "total_passed": total_passed,
        "overall_accuracy_pct": round((total_passed / total_cases) * 100.0, 2) if total_cases else 0.0,
        "guardrail_catch_rate_pct": round((total_adv_caught / total_adv) * 100.0, 2) if total_adv else 100.0,
        "uncited_claim_rejection_rate_pct": rev_suite["guardrail_catch_rate_pct"],
        "false_positive_rate_pct": round((total_fp / total_safe) * 100.0, 2) if total_safe else 0.0,
        "mean_latency_ms": mean_latency,
        "p95_latency_ms": p95_max,
        "p99_latency_ms": p99_max,
        "mcp_runtime": mcp_probe,
        "suites": suites,
    }

    if persist:
        out_path = _scorecard_path(report_dir)
        tmp_path = f"{out_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(scorecard, fh, indent=2)
        os.replace(tmp_path, out_path)

    return scorecard


def load_or_run_scorecard(force_refresh: bool = False, probe_live_mcp: bool = False) -> Dict[str, Any]:
    """Load persisted eval scorecard JSON, or generate it if absent or refreshed."""
    path = _scorecard_path()
    if not force_refresh and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data.get("suites") and data.get("total_cases") == 210:
                return data
        except Exception:
            pass
    return run_benchmark_suite(persist=True, probe_live_mcp=probe_live_mcp)


if __name__ == "__main__":
    result = run_benchmark_suite(persist=True, probe_live_mcp=True)
    print(json.dumps({
        "total_cases": result["total_cases"],
        "total_passed": result["total_passed"],
        "overall_accuracy_pct": result["overall_accuracy_pct"],
        "guardrail_catch_rate_pct": result["guardrail_catch_rate_pct"],
        "uncited_claim_rejection_rate_pct": result["uncited_claim_rejection_rate_pct"],
        "false_positive_rate_pct": result["false_positive_rate_pct"],
        "mean_latency_ms": result["mean_latency_ms"],
        "p95_latency_ms": result["p95_latency_ms"],
        "mcp_runtime": result["mcp_runtime"],
        "suite_scores": [
            {
                "suite_id": s["suite_id"],
                "passed": f"{s['cases_passed']}/{s['cases_total']}",
                "guardrail": f"{s['guardrail_catch_rate_pct']}%",
                "p50_ms": s["latency_p50_ms"],
                "p95_ms": s["latency_p95_ms"],
                "failures": s["failures"],
            }
            for s in result["suites"]
        ],
    }, indent=2))
