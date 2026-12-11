"""Summarise what a batch run produced.

The runner writes one JSON object per model and nothing reads it. Comparing
nine prompting pipelines -- which is the reason the pipelines exist -- meant
opening raw JSON by hand, so in practice nobody checked, and a run that lost
a third of its cases to rate limits looked exactly like one that did not.

    python -m evaluation.report                 # every model under output/
    python -m evaluation.report --json          # machine-readable
    python -m evaluation.report -o path/to/out  # a different output tree
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from update_workflow.config import load_config

#: Repository root -- where the LLM client writes its cost files,
#: because child processes run with the repository as their cwd.
ROOT = Path(__file__).resolve().parents[1]


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file() or not path.stat().st_size:
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _cost_files(root: Path, model: str) -> list[Path]:
    """Cost files for a model.

    Current output and cost files both spell `/` as `-`. The underscore
    variant keeps older cost files readable. The trailing glob also picks up
    `costs_<model>_<pipeline>.json` files from before the pipelines were
    removed, so an existing output tree still reports its spend.
    """
    seen: dict[Path, None] = {}
    for spelling in {model, model.replace("-", "_")}:
        for path in sorted(root.glob(f"costs_{spelling}.json")):
            seen[path] = None
        for path in sorted(root.glob(f"costs_{spelling}_*.json")):
            seen[path] = None
    return list(seen)


def summarise(results: dict[str, Any], incomplete: dict[str, Any],
              costs: list[Path]) -> dict[str, Any]:
    """Collapse one model's results into the numbers worth reading."""
    outcomes: Counter[str] = Counter()
    originals: Counter[str] = Counter()
    attempts_to_fix: Counter[int] = Counter()
    repaired = 0
    totals = {"prefixErrors": 0, "fixedErrors": 0, "unfixedErrors": 0, "newErrors": 0}

    for case in results.values():
        attempts = case.get("attempts") or []
        originals[case.get("originalFailureCategory", "UNKNOWN")] += 1
        if attempts:
            outcomes[attempts[-1].get("failureCategory", "UNKNOWN")] += 1
        successful = next(
            (attempt for attempt in attempts if attempt.get("successful")), None
        )
        if successful is not None:
            repaired += 1
            attempts_to_fix[successful.get("index", 0)] += 1
        for field in totals:
            # Error counts are per attempt; the run's total is their sum.
            totals[field] += sum(attempt.get(field, 0) for attempt in attempts)

    tokens = 0
    cost = 0.0
    priced = False
    for path in costs:
        for model_costs in _load_json(path).values():
            if not isinstance(model_costs, dict):
                continue
            tokens += model_costs.get("total_tokens", 0)
            cost += model_costs.get("total_cost", 0.0)
            # New records carry an explicit marker for a usable LiteLLM cost.
            # Older records have no marker, so fall back to their total.
            cost_known = model_costs.get("cost_known")
            priced = priced or (
                cost_known if isinstance(cost_known, bool)
                else model_costs.get("total_cost", 0.0) > 0
            )

    return {
        "cases": len(results),
        "repaired": repaired,
        "unrepaired": len(results) - repaired,
        "incomplete": len(incomplete),
        "originalFailureCategory": dict(originals.most_common()),
        "finalCategory": dict(outcomes.most_common()),
        "attemptsToFix": dict(sorted(attempts_to_fix.items())),
        "errors": totals,
        "tokens": tokens,
        "cost": round(cost, 4),
        # Distinguishes a LiteLLM-reported charge from an unpriced call.
        "costKnown": priced,
    }


def discover(output_root: Path) -> dict[str, dict[str, Any]]:
    """Every model with a results file under the output tree."""
    reports: dict[str, dict[str, Any]] = {}
    for results_path in sorted(output_root.glob("*/result_repair_*.json")):
        model = results_path.parent.name
        incomplete_path = results_path.parent / f"incomplete_{model}.json"
        reports[model] = summarise(
            _load_json(results_path),
            _load_json(incomplete_path),
            _cost_files(ROOT, model),
        )
    return reports


def _percent(part: int, whole: int) -> str:
    return f"{100.0 * part / whole:5.1f}%" if whole else "    --"


def _counts(counter: dict[Any, int], indent: str = "    ") -> list[str]:
    if not counter:
        return [f"{indent}(none)"]
    width = max(len(str(key)) for key in counter)
    return [f"{indent}{str(key):<{width}}  {value}" for key, value in counter.items()]


def format_report(reports: dict[str, dict[str, Any]]) -> str:
    if not reports:
        return ("No results found. Point --output at a tree containing "
                "<model>/result_repair_<model>.json.")

    lines: list[str] = []
    for model, report in reports.items():
        cases = report["cases"]
        lines.append(f"{model}")
        lines.append(f"  cases       {cases}")
        lines.append(f"  repaired    {report['repaired']:>4}  {_percent(report['repaired'], cases)}")
        lines.append(f"  unrepaired  {report['unrepaired']:>4}  {_percent(report['unrepaired'], cases)}")
        if report["incomplete"]:
            lines.append(
                f"  incomplete  {report['incomplete']:>4}  "
                "(no verdict; not counted above, re-run to retry)"
            )
        lines.append("  original failure")
        lines.extend(_counts(report["originalFailureCategory"]))
        lines.append("  final category")
        lines.extend(_counts(report["finalCategory"]))
        if report["attemptsToFix"]:
            lines.append("  repaired on attempt")
            lines.extend(_counts(report["attemptsToFix"]))
        errors = report["errors"]
        lines.append(
            "  errors      "
            f"{errors['prefixErrors']} seen, {errors['fixedErrors']} fixed, "
            f"{errors['unfixedErrors']} unfixed, {errors['newErrors']} introduced"
        )
        if report["tokens"]:
            cost = f"${report['cost']:.4f}" if report["costKnown"] else "unpriced"
            lines.append(f"  tokens      {report['tokens']} ({cost})")
        lines.append("")

    if len(reports) > 1:
        lines.append("comparison")
        width = max(len(model) for model in reports)
        for model, report in sorted(
            reports.items(), key=lambda item: -item[1]["repaired"]
        ):
            lines.append(
                f"  {model:<{width}}  {report['repaired']:>4}/{report['cases']:<4} "
                f"{_percent(report['repaired'], report['cases'])}"
            )
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m evaluation.report",
        description="Summarise the results of one or more benchmark runs.",
    )
    parser.add_argument("-o", "--output", type=Path, default=None,
                        help="output tree to read (default: $OUTPUT_PATH, else output/)")
    parser.add_argument("--json", action="store_true",
                        help="emit the summary as JSON instead of text")
    args = parser.parse_args(argv)

    load_config()
    output_root = args.output or Path(os.getenv("OUTPUT_PATH", "output"))
    if not output_root.is_absolute():
        output_root = ROOT / output_root
    if not output_root.is_dir():
        parser.error(f"no such output directory: {output_root}")

    reports = discover(output_root)
    if args.json:
        print(json.dumps(reports, indent=2))
    else:
        print(format_report(reports), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
