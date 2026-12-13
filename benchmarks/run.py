"""Run the same labeled inputs against either FinFly revision in memory."""

import argparse
import asyncio
import json
import logging
import math
import os
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from statistics import median
from time import perf_counter

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
os.environ["DB_URL"] = "sqlite+aiosqlite:///:memory:"

KEYS = ("date", "amount_minor", "currency", "category", "kind")


def observed(tx):
    if tx is None:
        return None
    minor = getattr(tx, "amount_minor", None)
    if not hasattr(tx, "amount_minor"):
        minor = int(
            Decimal(str(tx.amount)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            * 100
        )
    return {
        "date": tx.purchase_date.isoformat() if tx.purchase_date else None,
        "amount_minor": minor,
        "currency": tx.currency,
        "category": tx.category,
        "kind": getattr(
            tx, "kind", "own_transfer" if tx.is_transfer else "expense"
        ),
    }


def metrics(results):
    n = len(results)
    errors = Counter(row["outcome"] for row in results)
    matches = Counter()
    types = Counter()
    successes = 0
    seconds = []
    for row in results:
        expected, actual = row["expected"], row["actual"]
        types[
            expected["kind"] or "уточнить",
            ((actual["kind"] or "уточнить") if actual else row["outcome"]),
        ] += 1
        by_field = {
            field: actual is not None and actual[field] == expected[field]
            for field in KEYS
        }
        matches.update(key for key in KEYS if by_field[key])
        successes += row["outcome"] == "saved" and all(by_field.values())
        seconds.append(row["seconds"])
    seconds.sort()
    return {
        "n": n,
        "fields": {key: [matches[key], n] for key in KEYS},
        "extraction": [
            sum(matches[key] for key in KEYS if key != "category"),
            n * (len(KEYS) - 1),
        ],
        "without_correction": [successes, n],
        "type_matrix": [
            [expected, actual, count]
            for (expected, actual), count in sorted(types.items())
        ],
        "median_s": median(seconds) if n else None,
        "p95_s": seconds[math.ceil(0.95 * n) - 1] if n else None,
        "timeouts": [errors["timeout"], n],
        "outcomes": dict(errors),
    }


async def run(args):
    from finfly.db.engine import init_db
    from finfly.services.receipts import process_receipt

    await init_db()
    with (args.corpus / f"{args.set}.jsonl").open(
        encoding="utf-8"
    ) as manifest:
        entries = [json.loads(line) for line in manifest]
    records = [row for row in entries if row["split"] == args.split]
    records = [row for row in records if row["id"] not in args.exclude]
    if args.limit:
        records = records[: args.limit]
    results = []
    for index, row in enumerate(records, 1):
        image = (
            (args.corpus / row["image"]).read_bytes()
            if "image" in row
            else None
        )
        started = perf_counter()
        actual, error = None, None
        try:
            async with asyncio.timeout(28):
                tx = await process_receipt(
                    index, image=image, text=row.get("text", "")
                )
            actual = observed(tx)
            outcome = "saved" if actual and all(actual.values()) else "clarify"
        except TimeoutError:
            outcome = "timeout"
        except Exception as failure:
            outcome = "error"
            error = type(failure).__name__
        report = {
            "id": row["id"],
            "expected": {key: row[key] for key in KEYS},
            "actual": actual,
            "outcome": outcome,
            "error": error,
            "seconds": round(perf_counter() - started, 4),
        }
        results.append(report)
        print(row["id"], outcome, error or "", flush=True)
    args.output.write_text(
        json.dumps(
            {"metrics": metrics(results), "rows": results},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("corpus", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument(
        "--set", choices=("receipts", "bank", "demo"), default="receipts"
    )
    cli.add_argument(
        "--split", choices=("control", "control2", "dev"), default="control2"
    )
    cli.add_argument("--limit", type=int)
    cli.add_argument("--exclude", action="append", default=[])
    cli.add_argument("--trace", action="store_true")
    args = cli.parse_args()
    if args.trace:
        logging.basicConfig(level=logging.WARNING)
        for name in (
            "finfly.services.agents.graph",
            "finfly.services.receipts",
        ):
            logging.getLogger(name).setLevel(logging.INFO)
    asyncio.run(run(args))
