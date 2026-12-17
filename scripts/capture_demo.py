"""Capture the demo scenes as terminal-style SVG screenshots for docs/DEMO.md.

Runs the real `pia` commands in-process with a recording console, in its own runtime folder
(var/capture), and saves one SVG per scene to docs/demo/. GitHub renders the SVGs inline.

    python scripts/capture_demo.py
"""

from __future__ import annotations

import os
import shlex
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / "var" / "capture"
OUT = ROOT / "docs" / "demo"
os.environ["PIA_HOME"] = str(HOME)
sys.path.insert(0, str(ROOT))

from rich.console import Console  # noqa: E402
from rich.terminal_theme import MONOKAI  # noqa: E402

from purchase_invoice_agent import cli  # noqa: E402

SCENES: list[tuple[str, str, list[str]]] = [
    ("01-ingest-and-process", "1. Ingest 33 invoices and let the agent work", ["init --reset", "ingest", "process"]),
    ("02-queue", "2. The review queue: state, trust tier, findings", ["queue"]),
    ("03-handled-well-show", "3. Handled well: INV-0002 coded to Prepaid from precedent", ["show INV-0002"]),
    ("04-handled-well-post", "4. Approve and post INV-0002", ["approve INV-0002 --user ravi", "post INV-0002"]),
    ("05-escalated-show", "5. Escalated: INV-0004, the agent asks finance", ["show INV-0004"]),
    ("06-escalated-answer", "6. Finance answers; separation of duties; approval",
     ['answer INV-0004 --ledger FA-IT-EQUIP --user priya --reason "new-joiner laptops, capitalize"',
      "approve INV-0004 --user priya", "approve INV-0004 --user ravi"]),
    ("07-posting-retry", "7. Posting retry: ERP saves then times out; no second posting",
     ["post INV-0004 --simulate timeout_after_commit", "post INV-0004", "post INV-0004", "erp"]),
    ("08-guardrail-frozen-account", "8. Guardrail: agent follows precedent into a frozen account", ["show INV-0029"]),
    ("09-guardrail-fake-citation", "9. Guardrail: agent cites a record no tool returned", ["show INV-0011"]),
    ("10-approval-limit", "10. Approval limit: senior approver above ₹5,00,000",
     ["approve INV-0027 --user ravi", "approve INV-0027 --user meera"]),
    ("11-audit-trail", "11. Audit trail: every step, hash-chained and verified", ["audit INV-0004"]),
]


def run(console: Console, cmd: str) -> None:
    console.print(f"[bold yellow]PS> pia {cmd}[/]")
    try:
        cli.app(shlex.split(cmd), standalone_mode=False)
    except SystemExit:
        pass
    except Exception as e:  # typer/click Exit from refused actions is expected output, not a failure
        if type(e).__name__ not in ("Exit",):
            raise
    console.print()


def main() -> int:
    if HOME.exists():
        shutil.rmtree(HOME)
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    console = Console(record=True, width=150, force_terminal=True, color_system="truecolor", legacy_windows=False)
    cli.console = console  # every command prints through this recorder
    for name, title, commands in SCENES:
        for c in commands:
            run(console, c)
        console.save_svg(str(OUT / f"{name}.svg"), title=title, theme=MONOKAI, clear=True)
        print(f"saved docs/demo/{name}.svg")
    return 0


if __name__ == "__main__":
    sys.exit(main())
