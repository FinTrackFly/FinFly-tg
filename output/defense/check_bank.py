"""Run from the FinFly root with uv run --locked python check_bank.py."""
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.update(BOT_TOKEN="123456:TEST_ONLY", GIGACHAT_CREDENTIALS="test-only",
                  DB_URL="sqlite+aiosqlite:///:memory:")
sys.path.insert(0, str(Path.cwd() / "benchmarks"))
from corpus import generate
from finfly.services.agents.parser import parse_bank
from finfly.core.operations import to_minor

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    generate(root, Path("/usr/share/fonts/truetype/dejavu"))
    cases = (root / "bank.jsonl").read_text(encoding="utf-8").splitlines()
    hits = 0
    stripped_hits = 0
    for line in cases:
        row = json.loads(line)
        parsed = parse_bank(row["text"])
        expected = tuple(row[key] or "" for key in ("amount_minor", "currency", "kind", "date"))
        actual = (to_minor(parsed.total) if parsed.total else "", parsed.currency,
                  parsed.kind or "", parsed.date or "") if parsed else None
        if row["split"] == "control2":
            clean = parse_bank(row["text"].removeprefix("Уведомление банка · "))
            if clean and (to_minor(clean.total), clean.currency, clean.kind or "", clean.date or "") == expected:
                stripped_hits += 1
        if actual == expected:
            hits += 1
        else:
            print(row["id"], actual, expected)
    print(f"Bank parser: {hits}/{len(cases)}")
    print(f"control2 without prefix: {stripped_hits}/8")
