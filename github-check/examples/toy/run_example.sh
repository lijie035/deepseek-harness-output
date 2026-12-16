#!/usr/bin/env bash
# Run the synthetic two-paper example end to end.
# Usage: bash examples/toy/run_example.sh [work-dir] [output-dir]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL="$(cd "$HERE/../.." && pwd)"
WORK="${1:-$(mktemp -d -t lkg-toy-work.XXXXXX)}"
OUT="${2:-$(mktemp -d -t lkg-toy-out.XXXXXX)}"
mkdir -p "$OUT"

python3 "$SKILL/scripts/lkg.py" bootstrap --input "$HERE/input" --work "$WORK"
python3 "$SKILL/scripts/lkg.py" build \
  --annotations "$HERE/annotations.json" \
  --normalized "$WORK/normalized" \
  --out "$OUT/graph.json" \
  --report "$WORK/build_report.json" \
  --export-dir "$OUT"
python3 "$SKILL/scripts/lkg.py" query \
  --graph "$OUT/graph.json" \
  --queries "$HERE/annotations.json" \
  --out "$OUT/query_results.json"
python3 "$SKILL/scripts/lkg.py" finalize \
  --graph "$OUT/graph.json" \
  --query-results "$OUT/query_results.json" \
  --normalized "$WORK/normalized" \
  --extra "$HERE/result_extra.json" \
  --out "$OUT/result.json" \
  --report "$WORK/finalize_report.json"
python3 "$SKILL/scripts/lkg.py" validate \
  --graph "$OUT/graph.json" \
  --normalized "$WORK/normalized" \
  --result "$OUT/result.json" \
  --report "$WORK/validation_report.json"

echo "Example complete."
echo "  work:   $WORK"
echo "  output: $OUT"
echo "  result: $OUT/result.json"
