---
name: weekly-skill
description: "Build an evidence-bound literature knowledge graph from supplied scientific papers, including entity/relation extraction, conservative cross-paper alignment, paragraph-level provenance, executable graph queries, and a contract-complete result.json. Use for 文献知识图谱构建, literature knowledge graph construction, evidence-grounded paper reading, alias/concept alignment, relation extraction, or queries that must trace back to paper paragraphs. Do not use for inventing unreported facts, PDF page numbers, or polished literature reviews."
---

# Literature Knowledge Graph Skill (`weekly-skill`)

This Skill converts the papers supplied in `/input` into a **source-bound knowledge graph** with an explicit alignment ledger, executable queries, and a structured `result.json`. It is for the platform's fixed literature-reading cases, not for writing a review or guessing missing content.

The core design is: **you read the papers and make semantic decisions; the scripts enforce evidence, direction, scope, and metadata isolation.** A graph edge is admitted only when its evidence is an explicit, verbatim paragraph snippet.

## Non-negotiable rules

1. **Read the actual input files.** `/input/task.md`, `/input/case.json`, the corpus manifest, and the materials are the authority. Do not assume content from file names or root metadata.
2. **Keep each paper's metadata separate.** A root DOI/title/authors in `material.json` belongs only to the paper it describes (usually the first). Never copy it to the second paper. `normalized/sources.json` is the authoritative source list after bootstrap.
3. **Use organization JATS paragraph IDs and exact quotes.** Copy the paragraph ID and a short verbatim span from `/app/work/read/<source_id>.txt`. Never use a self-created page number as a PDF page; this package has no PDF page locators. Any derived ID is marked and must not be presented as an official JATS ID.
4. **Entities must occur in the paper.** Do not fill in commonsense concepts. Set `scope` explicitly:
   - `concept`: a reusable method, task, metric, or material class.
   - `instance`: a paper-local sample, model instance, dataset, researcher, condition, or study-specific conclusion. `conclusion` must be `instance`.
5. **Only explicit, source-supported relations become edges.** Cooccurrence, an inference, or a statement attributed to another work is not the authors' direct finding. Set `attribution`, `strength`, and `hedge`; `strength=indirect|cooccurrence` is excluded from edges and kept in `excluded_relations` for audit.
6. **Never create cross-paper edges.** Every edge has exactly one `source_id` and its endpoints must be paper-local entities from that same source. A merged concept node does not create a cross-paper claim.
7. **Merge conservatively.** Cross-paper concept merges require a reviewed alignment. Cross-paper **instance** merges require a shared persistent identifier or explicit identity text; the same generic sample/model/dataset/condition name is not enough. Record `do_not_merge` for same-name different objects and `uncertain` when unresolved. Do not merge study-specific conclusions as concepts.
8. **Preserve conditions.** Keep cohort, sample, metric, dose, timepoint, dataset, and numeric value on the paper-local edge that states them. Never pool two papers' numbers into one conclusion.
9. **Run at least 3 real queries.** Include the answer subgraph, supporting evidence, and limitations. Report `not_found` honestly; absence from this graph is not proof of absence from the literature.
10. **Copy the case output contract.** Read `/input/case.json` and `/input/task.md`; every requested field must appear in `result.json`. Do not fabricate a value: use `null` and explain the unresolved field. Never write credentials or API keys into any output.

## Runtime layout

```text
SKILL_DIR=/skills/weekly-skill      # change only if installed elsewhere
WORK=/app/work
OUT=/app/output
```

Inputs: `/input/case.json`, `/input/task.md`, `/input/corpus-manifest.json`, `material.json`, per-paper materials, and possibly publisher XML.  
Outputs: `result.json`, `graph.json`, `query_results.json`, `nodes.jsonl`, `edges.jsonl`.

The complete runnable interfaces and examples are in:
- `references/protocol.md` — end-to-end method, file shapes, failure handling.
- `references/relation-vocabulary.md` — entity/relation/attribution vocabularies.
- `references/query-cookbook.md` — query operations and useful patterns.
- `references/input-revision.md` — task-specific rules for the two-paper input revision.
- `examples/toy/` — a clearly marked synthetic two-paper example (not an official case).
- `schemas/` — JSON schemas for annotations, graph, and result.

## Workflow

### 1. Bootstrap and read

```bash
python3 "$SKILL_DIR/scripts/lkg.py" bootstrap --input /input --work "$WORK"
python3 "$SKILL_DIR/scripts/lkg.py" contract --normalized "$WORK/normalized"
```

Then read `/input/task.md`, `/input/case.json`, `$WORK/case_brief.md`, `$WORK/bootstrap_report.json`, and every reading view `$WORK/read/*.txt` (each line is `[paragraph_id] paragraph text`). Check that each source has its own title/DOI and that the source IDs match the manifest. If bootstrap reports unmapped/mis-mapped files, write a small JSON map and rerun bootstrap, for example:

```json
{"primary-material.json": "source-id-from-manifest", "secondary-material.json": "other-source-id"}
```

```bash
python3 "$SKILL_DIR/scripts/lkg.py" bootstrap --input /input --work "$WORK" --source-map /app/work/source-map.json
```

If a source truly has no usable material, do not invent it: record an `input_missing`/`parse_failure` uncertainty and use `partial` or `cannot_determine`.
If no entities can be formed at all, `build --allow-empty` still produces an empty graph so `finalize` can emit a structured `cannot_determine` result. The finalizer also checks the source IDs expected by the corpus manifest and downgrades to `partial` if a paper was silently dropped.

### 2. Write evidence-bound annotations

Create an annotation directory (recommended, so each write stays small):

```bash
python3 "$SKILL_DIR/scripts/lkg.py" scaffold --normalized "$WORK/normalized" --out "$WORK/annotations" --split
```

Fill one `<source_id>.json` per paper with `source_id`, `entities`, and `relations`; fill `global.json` with `alignments`, `queries`, `uncertainties`, `conflicts`, `change_log`. A single combined annotations JSON is also accepted. See `examples/toy/annotations.json` for a complete synthetic example.

Minimal shapes:

```json
{
  "source_id": "SOURCE_ID",
  "entities": [
    {
      "local_id": "E1",
      "type": "method",
      "scope": "concept",
      "name": "random forest",
      "aliases": ["RF"],
      "mentions": [
        {"paragraph_id": "P1", "quote": "we evaluated random forest (RF)", "surface": "random forest"}
      ]
    }
  ],
  "relations": [
    {
      "local_id": "R1",
      "predicate": "OUTPERFORMS",
      "subject": "E1",
      "object": "E4",
      "attribution": "this_paper",
      "strength": "explicit",
      "hedge": "none",
      "conditions": {"cohort": "private cohort", "metric": "accuracy", "value": 0.82},
      "evidence": [
        {"paragraph_id": "P3", "quote": "random forest achieved an accuracy of 0.82"}
      ]
    }
  ]
}
```

- `mentions`/`evidence` require `paragraph_id` and a verbatim `quote`. `surface` (if present) must occur inside the quote.
- Relation attribution: `this_paper`, `cited` (name `attributed_to` if the text names it), `background`, `hypothesis`, `unknown`. Strength: `explicit`, `indirect`, `cooccurrence`. Hedge: `none`, `hedged`, `speculative`, `counterfactual`.
- Evidence strength is **not** a quality score: only `explicit` becomes an edge. Include `indirect`/`cooccurrence` only to document why it was excluded.
- Conditions are a small JSON object/string. If a claim spans two paragraphs, supply both evidence objects.
- For a relation with `attribution: cited`, use `claim_owner`/`attributed_to` honestly; it remains an attributed edge, never the paper's own finding.

### 3. Build the graph and review the audit

```bash
python3 "$SKILL_DIR/scripts/lkg.py" build \
  --annotations "$WORK/annotations" \
  --normalized "$WORK/normalized" \
  --out "$OUT/graph.json" \
  --report "$WORK/build_report.json" \
  --export-dir "$OUT"
```

Build fails rather than silently accepting a quote/paragraph mismatch, a missing entity, a vocabulary error, an instance over-merge, or contradictory alignment decisions. Fix every reported error; never delete evidence just to make a build pass.

Inspect `$WORK/build_report.json`:
- `warnings` — missing evidence coverage, non-explicit relations, questions still unanswered.
- `alignment_candidates` — cross-paper pairs that share a label/identifier. These are **not merged**. Add a `merge`, `do_not_merge`, or `uncertain` alignment with a rationale. Beware of same-name different objects (for example two different "study cohort" samples) and of instances with no shared persistent identifier.
- `excluded_relations` — retained for audit; do not re-add them as edges without new explicit text.

Alignment shape:

```json
{
  "alignment_id": "A1",
  "decision": "merge",
  "members": [
    {"source_id": "S1", "local_id": "E1"},
    {"source_id": "S2", "local_id": "E1"}
  ],
  "basis": "exact_name",
  "rationale": "Both papers name the same generic method concept; no shared model instance is claimed.",
  "preferred_label": "random forest",
  "group_id": "M:random_forest",
  "evidence": [
    {"source_id": "S1", "paragraph_id": "P1", "quote": "we evaluated random forest (RF)"},
    {"source_id": "S2", "paragraph_id": "Q1", "quote": "we evaluated random forest (RF)"}
  ],
  "confidence": "high"
}
```

Use `basis=shared_identifier` with identical identifiers, or `basis=explicit_identity_in_text` with verbatim identity evidence, for cross-paper instance merges. Concepts can use `exact_name`/`shared_alias`/`abbreviation_definition`/`alias_definition` when the evidence and rationale support it. `group_id` pins a stable node ID; use it when you need stable IDs for incremental work. Rebuild after editing alignments.

To rebuild on a later paper while retaining unchanged node IDs, pass `--previous-graph "$OUT/graph.json"` (a convenience, not a full versioned store).

### 4. Execute queries

Put at least 3 query objects in `global.json` (or pass a separate queries JSON). Each needs `query_id`, `question`, `operation`, and `params`.

```bash
python3 "$SKILL_DIR/scripts/lkg.py" query \
  --graph "$OUT/graph.json" \
  --queries "$WORK/annotations" \
  --out "$OUT/query_results.json"
```

Recommended query set:
- one direct relation check with a named relation (e.g. `relation_check` from method to comparator with `OUTPERFORMS`);
- one query that exposes paper-local conditions or values through a merged concept node (use `get_edges` with `subject` + `relation`);
- one provenance/evidence query (`node_evidence`, or `get_edges` + evidence);
- one genuine absence/unsupported/direction query (`relation_check` with `max_hops`, or a source-filtered query), reporting `not_found` with its limitation.

`not_found` means "not found in this graph", not "does not exist". `ambiguous` means the label matches multiple distinct nodes; use an explicit node ID. Paths are source-consistent by default; do not use `cross_source=true` to manufacture a cross-paper claim. See `references/query-cookbook.md` for all operations.

### 5. Write contract fields and finalize

Read `/input/case.json` and `/input/task.md` for the exact output contract. Build `$WORK/result_extra.json`:

```json
{
  "contract_fields": {
    "FIELD_NAME_REQUIRED_BY_CASE": "value from the papers",
    "another_field": {"nested": "value"}
  },
  "status": "success",
  "summary": "One paragraph on the supported result and its scope.",
  "limitations": ["Only what is genuinely limited."],
  "unresolved_fields": []
}
```

`status` must be one of `success`, `partial`, `cannot_determine`, `refused`. Use `success` only when the material was inspected, the graph has both sources and explicit edges, all requested fields are filled, and at least 3 queries executed without error/ambiguity. Use `partial` for missing fields, unresolved identities, or incomplete coverage; `cannot_determine` when the material cannot support the answer; `refused` only when you must decline. The finalizer downgrades an unsupported `success` claim rather than hiding objective gaps.

```bash
python3 "$SKILL_DIR/scripts/lkg.py" finalize \
  --graph "$OUT/graph.json" \
  --query-results "$OUT/query_results.json" \
  --normalized "$WORK/normalized" \
  --extra "$WORK/result_extra.json" \
  --out "$OUT/result.json" \
  --report "$WORK/finalize_report.json"

python3 "$SKILL_DIR/scripts/lkg.py" validate \
  --graph "$OUT/graph.json" \
  --normalized "$WORK/normalized" \
  --result "$OUT/result.json" \
  --report "$WORK/validation_report.json"
```

The finalizer copies every required contract field to the top level, fills missing ones with explicit `null`, records `unresolved_fields`, and downgrades the status to `partial`. If a requested field is not knowable, leave it `null` and say why in `limitations`; never make up a value. Overwriting protected base fields through `contract_fields` is ignored.

### 6. Final deliverables

Keep under `/app/output`: `result.json` (required), `graph.json`, `query_results.json`, `nodes.jsonl`, `edges.jsonl`. `result.json` includes `case_id`, `status`, `summary`, the full graph, executed queries, a unique-evidence table with source/paragraph/quote, alignment decisions, uncertainties, conflicts, limitations, change records, and all case contract fields.

Before finishing, confirm:
- Both papers are read; their metadata is not swapped.
- Every node/edge has evidence with source, JATS paragraph ID, and exact quote.
- No cross-paper edge exists; conditions and numeric values stay with their paper.
- Merge/do-not-merge/uncertain decisions are explicit; instances are not merged on generic labels.
- At least 3 queries were executed and evidence plus limitations are present.
- `result.json` has `case_id`, every requested field, an honest status, and `validate` passes.
- No credentials, API keys, or hidden material appear in outputs.

## Handling typical failures

| Situation | Action |
|---|---|
| Quote rejected as not verbatim | Re-copy the span from the reading view; do not alter the paper text. |
| No explicit relation found | Keep entities/uncertainties; record `no_direct_evidence` or `not_reported`; do not make a cooccurrence edge. |
| Same label, two objects | Add `do_not_merge` with both sources' evidence; keep instance nodes separate. |
| Possible same object, no identity evidence | Add `uncertain` with rationale; do not force a merge. |
| Ambiguous query label | Use the exact node ID from `graph.json`. |
| Missing/unparseable input | Record `input_missing` or `parse_failure`, set status `partial`/`cannot_determine`, continue with what exists. |
| PDF-only material | This version's automatic ingestion handles JSON and JATS XML. A PDF can only be used after an external PDF tool provides paragraph/page text; derived locations must be labeled as derived, not JATS IDs. |
| Contract field unknown | Use `null`, list it in `unresolved_fields`, explain in `limitations`, and use `partial`. |
| Build/query error | Read the error, fix the input annotation, rerun. Do not bypass the validator. |

This Skill deliberately focuses on evidence-bound extraction, conservative alignment, and executable queries. It does not claim formal logical reasoning, PDF page mapping, or benchmark scores.
