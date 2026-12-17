"""The HLD's state diagram and the code's transition table must describe the same lifecycle."""

import re
from pathlib import Path

from purchase_invoice_agent.state import TRANSITIONS

HLD = Path(__file__).resolve().parents[1] / "docs" / "HLD.md"


def test_hld_state_diagram_matches_code():
    text = HLD.read_text(encoding="utf-8")
    block = re.search(r"```mermaid\nstateDiagram-v2\n(.*?)```", text, re.S).group(1)
    in_doc = {(a, b) for a, b in re.findall(r"^\s*(\w+) --> (\w+)", block, re.M) if a != b}
    in_code = {(s.value, n.value) for s, nxt in TRANSITIONS.items() for n in nxt}
    assert in_doc == in_code, f"only in HLD: {sorted(in_doc - in_code)}; only in code: {sorted(in_code - in_doc)}"
