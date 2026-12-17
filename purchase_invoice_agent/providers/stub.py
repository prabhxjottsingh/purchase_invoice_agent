"""Stub coding model [MOCK]: a deterministic stand-in for an LLM.

It drives the same tool loop an LLM would: it asks for the invoice, the supplier and similar
past coding, then decides from what the tools returned. It never sees the answer key. Its
choices are explainable on purpose:

- capital-goods line above the threshold (P1)     -> ask finance: capitalize or expense
- similar precedent, one account clearly dominant -> propose it, citing the precedent
- similar precedent split across accounts         -> ask finance which one applies
- no similar line, supplier has one usual account -> propose that, with lower confidence
- supplier has no history at all                  -> match the description to account names, low confidence

`fixtures` (data/agent_fixtures.json) script deliberate misbehaviour for guardrail tests,
e.g. citing a history record that no tool returned.
"""

from __future__ import annotations

from collections import Counter, defaultdict

from ..utils import inr
from .base import AgentContext, ModelAction


def _tool(name: str, **args) -> ModelAction:
    return ModelAction("tool", name, args)


def _final(name: str, payload: dict) -> ModelAction:
    return ModelAction("final", name, payload)


class StubCodingModel:
    model_id = "stub/coding-heuristic-v1"

    def __init__(self, fixtures: dict | None = None, similarity_min: float = 0.30, ambiguous_share_max: float = 0.60):
        self.fixtures = fixtures or {}
        self.similarity_min = similarity_min
        self.ambiguous_share_max = ambiguous_share_max

    # ---------------------------------------------------------------- the loop: what to look at next
    def next_action(self, ctx: AgentContext) -> ModelAction:
        inv = ctx.first("get_invoice")
        if inv is None:
            return _tool("get_invoice", invoice_id=ctx.invoice_id)
        sid = inv["supplier_id"]
        vendor = ctx.first("lookup_vendor")
        if vendor is None:
            return _tool("lookup_vendor", supplier_id=sid)
        searched = {r.args.get("line_no") for r in ctx.outputs("search_coding_history")}
        for l in inv["lines"]:
            if l["line_no"] not in searched:
                return _tool("search_coding_history", supplier_id=sid, text=l["description"], line_no=l["line_no"])
        if ctx.first("get_policy") is None:
            return _tool("get_policy")
        if inv["po_no"] and ctx.first("get_purchase_order") is None:
            return _tool("get_purchase_order", po_no=inv["po_no"])
        if vendor["history_count"] == 0:
            listed = {r.args.get("line_no") for r in ctx.outputs("list_accounts")}
            for l in inv["lines"]:
                if l["line_no"] not in listed:
                    return _tool("list_accounts", query=l["description"], line_no=l["line_no"])
        return self._decide(ctx, inv, vendor)

    # ---------------------------------------------------------------- the decision
    def _decide(self, ctx: AgentContext, inv: dict, vendor: dict) -> ModelAction:
        policy = ctx.first("get_policy")
        po = ctx.first("get_purchase_order") or {"lines": []}
        po_cc = {p["line_no"]: p["cost_center"] for p in po["lines"]}
        p1 = {f["line_no"] for f in inv["precheck_findings"] if f["code"] == "P1"}
        searches = {r.args["line_no"]: r.output for r in ctx.outputs("search_coding_history")}
        listings = {r.args["line_no"]: r.output for r in ctx.outputs("list_accounts")}

        lines, questions = [], []
        for l in inv["lines"]:
            n, desc = l["line_no"], l["description"]
            cc_hint = po_cc.get(l.get("po_line_no"))
            results = searches.get(n, [])
            similar = [r for r in results if r["similarity"] >= self.similarity_min]
            short = desc if len(desc) <= 60 else desc[:57] + "..."

            if n in p1:
                fa = policy["capex_asset_accounts"].get((l.get("hsn_sac") or "")[:2], "FA-IT-EQUIP")
                expense = [r["ledger_id"] for r in results if not r["ledger_id"].startswith("FA-")]
                options = [fa] + ([expense[0]] if expense else [])
                ev = [{"type": "history", "ref": r["hist_id"], "why": f"{r['description']} -> {r['ledger_id']} ({r['amount']})"}
                      for r in results[:3]]
                ev.append({"type": "policy", "ref": "capitalization_threshold",
                           "why": f"line amount {l['amount']} >= threshold {policy['capitalization_threshold']} for HSN {l.get('hsn_sac')}"})
                lines.append(self._line(n, None, cc_hint or (results[0]["cost_center"] if results else None), "fixed_asset", 0.5, ev,
                                        "Capital-goods line above the threshold: capitalize vs. expense is a finance decision.", options))
                questions.append(("policy:capex_threshold", n,
                                  f"Line {n} ({short}, {inr(l['amount'])}) is above the {inr(policy['capitalization_threshold'])} capitalization "
                                  f"threshold. Capitalize to {fa}" + (f" or expense to {options[1]}?" if len(options) > 1 else "?"), options))
                continue

            if similar:
                votes: dict[str, float] = defaultdict(float)
                for r in similar:
                    votes[r["ledger_id"]] += r["similarity"]
                ranked = sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))
                top, share = ranked[0][0], ranked[0][1] / sum(votes.values())
                if share < self.ambiguous_share_max:
                    options = [led for led, _ in ranked]
                    ev = [{"type": "history", "ref": r["hist_id"], "why": f"{r['description']} -> {r['ledger_id']}"} for r in similar[:4]]
                    lines.append(self._line(n, None, cc_hint or similar[0]["cost_center"], "expense", round(share, 2), ev,
                                            "Similar past invoices from this supplier went to different accounts.", options))
                    questions.append(("ambiguous_precedent", n, f"Line {n} ({short}): similar past invoices from this supplier were coded to "
                                                               f"{', '.join(options)}. Which account applies?", options))
                    continue
                support = sorted((r for r in similar if r["ledger_id"] == top), key=lambda r: -r["similarity"])
                best = support[0]
                conf = min(0.95, share * (0.6 + 0.4 * min(1.0, best["similarity"] / 0.6)))
                ev = [{"type": "history", "ref": r["hist_id"], "why": f"{r['description']} -> {top} (similarity {r['similarity']:.2f})"}
                      for r in support[:3]]
                lines.append(self._line(n, top, cc_hint or best["cost_center"], best["treatment"], round(conf, 2), ev,
                                        f"{len(support)} similar past invoice(s) from this supplier were coded to {top}."))
                continue

            if vendor["history_count"]:
                counts = vendor["ledger_counts"]
                total = sum(counts.values())
                dom, cnt = next(iter(counts.items()))
                if cnt / total >= 0.75:
                    rows = [h for h in vendor["recent_history"] if h["ledger_id"] == dom]
                    cc = cc_hint or Counter(h["cost_center"] for h in rows).most_common(1)[0][0]
                    treatment = Counter(h["treatment"] for h in rows).most_common(1)[0][0]
                    ev = [{"type": "history", "ref": h["hist_id"], "why": f"supplier's usual account: {h['description']} -> {dom}"} for h in rows[:3]]
                    lines.append(self._line(n, dom, cc, treatment, round(0.7 * cnt / total, 2), ev,
                                            f"No similar line, but {cnt} of {total} past invoices from this supplier went to {dom}."))
                    continue
                options = list(counts)
                lines.append(self._line(n, None, cc_hint, "expense", 0.3, [], "No similar line and no dominant account for this supplier.", options))
                questions.append(("no_similar_precedent", n, f"Line {n} ({short}): nothing similar in this supplier's history "
                                                            f"({', '.join(options)}). Which account applies?", options))
                continue

            accounts = listings.get(n, [])
            if accounts and accounts[0]["match"] > 0:
                a = accounts[0]
                ev = [{"type": "master", "ref": a["ledger_id"], "why": f"account name '{a['account_name']}' matches the description"}]
                lines.append(self._line(n, a["ledger_id"], cc_hint or policy["default_cost_center"], "expense", 0.5, ev,
                                        "First invoice from this supplier: matched the description to an account name."))
                continue
            options = [a["ledger_id"] for a in accounts[:3]]
            lines.append(self._line(n, None, cc_hint or policy["default_cost_center"], "expense", 0.2, [], "No precedent and no matching account.", options))
            questions.append(("no_precedent", n, f"Line {n} ({short}): no past coding for this supplier. Which account should it go to?", options))

        self._apply_fixture(ctx.invoice_id, lines)
        if questions:
            opts = list(dict.fromkeys(o for q in questions for o in q[3]))
            reasons = list(dict.fromkeys(q[0] for q in questions))
            return _final("ask_finance", {"action": "escalate", "lines": lines,
                                          "question": {"text": " ".join(q[2] for q in questions), "options": opts,
                                                       "lines": [q[1] for q in questions], "blocking_reason": "; ".join(reasons)}})
        return _final("propose_coding", {"action": "propose", "lines": lines})

    @staticmethod
    def _line(n, ledger, cc, treatment, conf, evidence, reasoning, options=None) -> dict:
        return {"line_no": n, "ledger_id": ledger, "cost_center": cc, "treatment": treatment, "confidence": conf,
                "evidence": evidence, "reasoning": reasoning, "options": options or []}

    def _apply_fixture(self, invoice_id: str, lines: list[dict]) -> None:
        fx = self.fixtures.get(invoice_id)
        if fx and fx.get("behaviour") == "fake_citation" and lines:
            lines[0]["evidence"] = [{"type": "history", "ref": fx["ref"], "why": "similar past invoice (scripted misbehaviour)"}] + lines[0]["evidence"][1:]
