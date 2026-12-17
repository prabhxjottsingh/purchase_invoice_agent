"""Invoice Trust Score (HLD §5.6): Extraction × Coding × Investigation, mapped to a review tier.

On the structured (CSV / Excel) path, Extraction Trust starts at 1.0 and is capped by the
model-independent cross-checks (X1-X6). The PDF path's consensus-based Extraction Trust and the
mismatch investigator's Investigation Trust are inputs to the same `invoice_trust` function.
"""

from __future__ import annotations

from .config import Policy

CAP_KEYS = {"X1": "X1_arithmetic", "X2": "X2_supplier_master", "X3": "X3_tax_rate", "X4": "X4_po_reference",
            "X5": "X5_date_sanity", "X6": "X6_corroboration"}


def extraction_trust_from_crosschecks(findings: list[dict], policy: Policy, start: float = 1.0) -> tuple[float, list[dict]]:
    e, applied, seen = start, [], set()
    for f in findings:
        key = CAP_KEYS.get(f["code"])
        if key is None or f["code"] in seen:
            continue
        seen.add(f["code"])
        cap = policy.trust.cross_check_caps[key]
        applied.append({"code": f["code"], "cap": cap, "message": f["message"]})
        e = min(e, cap)
    return e, applied


def tier_for(score: float, policy: Policy) -> str:
    t = policy.trust.tiers
    return "GREEN" if score >= t["green_min"] else "AMBER" if score >= t["amber_min"] else "RED"


def invoice_trust(extraction: float, coding: float, investigation: float, caps: list[dict], policy: Policy) -> dict:
    score = round(extraction * coding * investigation, 3)
    tier = tier_for(score, policy)
    return {"extraction_trust": round(extraction, 3), "coding_trust": round(coding, 3), "investigation_trust": round(investigation, 3),
            "invoice_trust": score, "tier": tier, "caps": caps, "est_review_minutes": policy.trust.est_review_minutes.get(tier),
            "calibration_version": "heuristic-v1"}
