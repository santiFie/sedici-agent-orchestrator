"""
Reporte de las métricas de recuperación entre lotes (§4.11, D-E del plan de cierre).

Recorre `runs/*/error_metrics.json` (los escribe FinalizePipeline), muestra una fila por
lote y el resumen agregado de todos los eventos, y opcionalmente guarda la cobertura por
code en un CSV. No depende de LangSmith.

Uso:
    python scripts/error_metrics_report.py                  # runs/ del proyecto
    python scripts/error_metrics_report.py --runs-dir otra/carpeta --csv cobertura.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from packages.bulk_import.errors.metrics import LEVELS, summarize  # noqa: E402
from packages.bulk_import.errors.recovery import RecoveryEvent  # noqa: E402
from packages.bulk_import.nodes.termination_node import ERROR_METRICS_FILE  # noqa: E402


def load_runs(runs_dir: Path) -> list[tuple[str, dict[str, Any], list[RecoveryEvent]]]:
    """(lote, archivo leído, eventos) de cada `error_metrics.json`, ordenados por lote."""
    runs = []
    for path in sorted(runs_dir.glob(f"*/{ERROR_METRICS_FILE}")):
        data = json.loads(path.read_text(encoding="utf-8"))
        events = [RecoveryEvent.model_validate(event) for event in data.get("events", [])]
        runs.append((path.parent.name, data, events))
    return runs


def _fmt(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.2f}"


def print_report(runs: list[tuple[str, dict[str, Any], list[RecoveryEvent]]]) -> dict[str, Any]:
    """Imprime la tabla por lote y el resumen agregado; devuelve el resumen agregado."""
    header = f"{'Lote':<45} {'Estado':<10} {'Errores':>7} {'HITL':>6} {'Interv.':>7} {'Absorb.':>7} {'T. rec. (s)':>11}"
    print(header)
    print("-" * len(header))
    for name, data, events in runs:
        summary = summarize(events)
        print(
            f"{name[:45]:<45} {data.get('pipeline_status', '?'):<10} {summary['occurrences']:>7} "
            f"{_fmt(summary['hitl_escalation_rate']):>6} {summary['human_interventions']:>7} "
            f"{_fmt(summary['transient_absorbed_rate']):>7} {_fmt(summary['mean_recovery_time_s']):>11}"
        )

    total = summarize(event for _, _, events in runs for event in events)
    print("\nAgregado de todos los lotes")
    for key in ("occurrences", "hitl_escalation_rate", "human_interventions",
                "transient_absorbed_rate", "mean_recovery_time_s", "agent_resolutions"):
        print(f"  {key:<24} {total[key] if total[key] is not None else '-'}")

    print("\nCobertura por code (resueltos por nivel / ocurrencias)")
    for code, row in total["coverage"].items():
        resolved = " ".join(f"N{level}={row['resolved'][level]}" for level in LEVELS)
        others = ", ".join(f"{outcome}={count}" for outcome, count in row["outcomes"].items())
        print(f"  {code:<32} {row['occurrences']:>4}  {resolved}  {others}")
    return total


def write_coverage_csv(total: dict[str, Any], path: Path) -> None:
    """Cobertura agregada por code, una fila por code."""
    outcomes = sorted({outcome for row in total["coverage"].values() for outcome in row["outcomes"]})
    fields = ["code", "occurrences", *(f"resolved_l{level}" for level in LEVELS), *outcomes]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for code, row in total["coverage"].items():
            writer.writerow({
                "code": code,
                "occurrences": row["occurrences"],
                **{f"resolved_l{level}": row["resolved"][level] for level in LEVELS},
                **{outcome: row["outcomes"].get(outcome, 0) for outcome in outcomes},
            })


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Métricas de recuperación agregadas entre lotes.")
    parser.add_argument("--runs-dir", type=Path, default=PROJECT_ROOT / "runs", help="Carpeta con un directorio por lote.")
    parser.add_argument("--csv", type=Path, help="Guarda la cobertura por code en este CSV.")
    args = parser.parse_args(argv)

    runs = load_runs(args.runs_dir)
    if not runs:
        print(f"No hay archivos {ERROR_METRICS_FILE} en '{args.runs_dir}'.")
        return 1
    total = print_report(runs)
    if args.csv:
        write_coverage_csv(total, args.csv)
        print(f"\nCobertura guardada en '{args.csv}'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
