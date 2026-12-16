# weekly-skill — evidence-bound literature knowledge graph

Version: 1.0.0  
Target: Reading-15 “文献知识图谱构建” Skill-authoring case  
Entry point: `SKILL.md`  
Runtime: Python 3.9+ (standard library only; no network, no third-party packages)

This package is a Skill for turning supplied scientific papers into a
**source-bound knowledge graph**, deciding cross-paper alignments explicitly,
running evidence-returning queries, and producing a contract-complete
`result.json`. The evaluation platform supplies the three fixed cases; the
included `examples/toy` case is synthetic and is only for testing and interface
illustration.

## Quick start

The Skill is intended to be installed at `/skills/weekly-skill`.

```bash
export SKILL_DIR=/skills/weekly-skill
export WORK=/app/work
export OUT=/app/output

python3 "$SKILL_DIR/scripts/lkg.py" bootstrap --input /input --work "$WORK"
python3 "$SKILL_DIR/scripts/lkg.py" contract --normalized "$WORK/normalized"
python3 "$SKILL_DIR/scripts/lkg.py" scaffold --normalized "$WORK/normalized" \
  --out "$WORK/annotations" --split
# read the papers and fill $WORK/annotations/*.json
python3 "$SKILL_DIR/scripts/lkg.py" build --annotations "$WORK/annotations" \
  --normalized "$WORK/normalized" --out "$OUT/graph.json" \
  --report "$WORK/build_report.json" --export-dir "$OUT"
python3 "$SKILL_DIR/scripts/lkg.py" query --graph "$OUT/graph.json" \
  --queries "$WORK/annotations" --out "$OUT/query_results.json"
# write $WORK/result_extra.json using /input/case.json and /input/task.md
python3 "$SKILL_DIR/scripts/lkg.py" finalize --graph "$OUT/graph.json" \
  --query-results "$OUT/query_results.json" --normalized "$WORK/normalized" \
  --extra "$WORK/result_extra.json" --out "$OUT/result.json"
python3 "$SKILL_DIR/scripts/lkg.py" validate --graph "$OUT/graph.json" \
  --normalized "$WORK/normalized" --result "$OUT/result.json"
```

See `SKILL.md` for the required workflow and `references/protocol.md` for the
full method. The runnable synthetic example lives in `examples/toy/`.

## Package layout

| Path | Purpose |
|---|---|
| `SKILL.md` | Skill instructions loaded with the package (valid name/description frontmatter) |
| `scripts/lkg.py` | CLI: bootstrap, scaffold, build, query, validate, finalize, contract |
| `scripts/lkg_lib/` | Standard-library implementation modules |
| `references/` | Protocol, vocabularies, query cookbook, task-specific input revision |
| `schemas/` | JSON Schemas for annotations, graph export, and final result |
| `examples/toy/` | Synthetic two-paper input, annotations, contract-filling example, commands, illustrative output |
| `tests/` | Regression tests and package self-check |
| `SUBMISSION.md` | Required submission note: 好任务 / 好作品 / 好效果 |
| `README.md` | This file |

## Design guarantees

- Every graph node and edge has a paragraph-ID-bound, verbatim evidence quote.
- Only `strength=explicit` relations become edges; `indirect` and `cooccurrence`
  remain in `excluded_relations` for audit.
- Every edge is paper-local; cross-source concept merges never create a
  cross-paper claim.
- Cross-paper instances need a shared persistent identifier or explicit identity
  evidence; generic label equality is not enough.
- Source metadata is isolated per paper (no root metadata leakage).
- The finalizer checks required contract fields, missing sources, query
  coverage, and stale query results, and downgrades optimistic statuses.
- Malformed/missing material can produce an explicitly partial or
  `cannot_determine` result instead of a fabricated success.

## Testing

```bash
python3 -m unittest discover -s tests -v
python3 tests/run_selfcheck.py
```

The 17 tests cover metadata isolation, evidence verbatim validation, instance
over-merge rejection, contradictory alignment decisions, source-bound edges,
query direction and absence, contract completeness, honest status downgrades,
split annotations, candidates, empty graphs, and stable IDs.

## Provenance and scope

All code and example text in this package were written for this task. The two
papers in `examples/toy/input` are fictional and clearly labeled; DOIs under
`10.5555` and `.invalid` URLs are synthetic placeholders. No official fixed-case
answers, benchmark scores, credentials, or API keys are included. The platform
will generate the official base/Skill comparison and scores. Automatic
ingestion covers JSON/XML paragraph material corresponding to this case; PDF
page mapping, RDF/OWL export, and a full versioned graph database are outside
this version's scope.
