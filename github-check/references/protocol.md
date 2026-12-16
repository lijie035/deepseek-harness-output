# LKG protocol: from papers to verifiable graph results

This is the full method behind `SKILL.md`. The toolkit is deliberately
stdlib-only and file-based: an Agent reads the papers and writes structured
annotations; the scripts validate every paragraph/quote, enforce vocabularies
and merge rules, assemble the graph, execute queries, and compose `result.json`.

## 1. Scope and success condition

This Skill is for tasks that ask for a **literature knowledge graph** from the
supplied papers: entities and relations, alias/concept alignment, source
binding, graph export, and query answers that return to the actual text. It is
not a generic summarizer. A polished narrative with no traceable evidence is a
failure, not a shortcut.

Minimum accepted output:

- a graph containing real paper entities and explicitly supported relations
  from the supplied source(s);
- at least one evidence item per node and edge, with source, paragraph ID, and
  verbatim quote;
- an explicit alignment ledger including non-merges/uncertain candidates;
- at least 3 actually executed queries with results, evidence, and limitations;
- a contract-complete `result.json` with honest status and uncertainty.

The platform supplies the fixed cases and generates the base/Skill comparison.
Never write official-case answers into the Skill, and never claim benchmark
scores you did not observe.

## 2. Paths and environment

```bash
SKILL_DIR=/skills/weekly-skill
WORK=/app/work
OUT=/app/output
```

The entry point is `scripts/lkg.py`. It adds its own directory to `sys.path`, so
relative imports work when installed elsewhere. Python 3.9+ is sufficient; no
third-party packages are required. For unusual installations, set `SKILL_DIR`
to the directory containing `SKILL.md` and `scripts/`.

Commands used in a complete run:

```bash
python3 "$SKILL_DIR/scripts/lkg.py" bootstrap --input /input --work "$WORK"
python3 "$SKILL_DIR/scripts/lkg.py" contract --normalized "$WORK/normalized"
python3 "$SKILL_DIR/scripts/lkg.py" scaffold --normalized "$WORK/normalized" --out "$WORK/annotations" --split
# write $WORK/annotations/*.json from actual reading
python3 "$SKILL_DIR/scripts/lkg.py" build --annotations "$WORK/annotations" \
  --normalized "$WORK/normalized" --out "$OUT/graph.json" \
  --report "$WORK/build_report.json" --export-dir "$OUT"
# review build_report.json, add alignments / queries, rebuild as needed
python3 "$SKILL_DIR/scripts/lkg.py" query --graph "$OUT/graph.json" \
  --queries "$WORK/annotations" --out "$OUT/query_results.json"
# write $WORK/result_extra.json from case.json/task.md
python3 "$SKILL_DIR/scripts/lkg.py" finalize --graph "$OUT/graph.json" \
  --query-results "$OUT/query_results.json" --normalized "$WORK/normalized" \
  --extra "$WORK/result_extra.json" --out "$OUT/result.json" \
  --report "$WORK/finalize_report.json"
python3 "$SKILL_DIR/scripts/lkg.py" validate --graph "$OUT/graph.json" \
  --normalized "$WORK/normalized" --result "$OUT/result.json"
```

## 3. Input discovery and normalization

`bootstrap` treats the input directory as the authority, not file names.

1. It locates `case.json` (explicit or by name), reads `case_id`, the raw
   `output_contract`, and `task.md`.
2. It locates a manifest by name or by a metadata-only document (`sources`,
   `papers`, `corpus`, etc.), and normalizes each source's ID, DOI, title,
   authors, license, URLs, and hashes. A document containing paragraphs is never
   mistaken for a manifest.
3. It extracts paragraphs from:
   - a source container object with `paragraphs`/`body`/`sections`;
   - one paper per file with `source_id` + `paragraphs`;
   - an aggregated index whose paragraph rows carry their own `source_id`;
   - a mapping of `paragraph_id -> text`;
   - a bare per-paper paragraph list/mapping;
   - JATS XML (`<p id="...">` in the body and abstract).
4. The wrapper's root title/DOI/authors are **not** copied to child papers. A
   source container that has its own metadata keeps it. If the manifest maps by
   file name or role, the manifest entry supplies metadata; otherwise the
   record's own DOI/title is used. Unmatched sources are warnings and can be
   corrected with `--source-map`.
5. It writes:
   - `<work>/normalized/sources.json` — per-source metadata, `files`, `hashes`,
     `paragraph_count`, `derived_paragraph_ids`;
   - `<work>/normalized/paragraphs.jsonl` — one record per paragraph with
     `source_id`, `paragraph_id`, normalized `text`, `section`, `kind`,
     `official_paragraph_id`;
   - `<work>/normalized/case_profile.json` — case ID, raw contract, detected
     required fields, expected source IDs;
   - `<work>/read/<source>.txt` — `[paragraph_id] paragraph text`, one
     paragraph per line;
   - `<work>/case_brief.md` and `<work>/bootstrap_report.json`.

Input shapes accepted include top-level wrappers named `sources`, `papers`,
`documents`, `articles`, `corpus`, `materials`, `items`, `records`, and nested
maps. A paragraph list/dictionary is deduplicated across representations of the
same source+ID; JSON representations take priority over XML for text (the XML
remains available for verification). If texts differ, a warning records the
choice.

`--source-map` is a JSON object whose keys can be a file name, relative path,
file stem, DOI, title, or container source ID, and whose values are manifest
`source_id`s. Use it only after inspecting the report. For example:

```json
{"primary-material.json": "S1", "secondary-material.json": "S2"}
```

A manifest source with no paragraphs mapped to it produces a warning; an empty
result is not silently treated as complete. `expected_source_ids` in
`case_profile.json` is later checked by the finalizer to prevent a `success`
that silently dropped a paper.

### Reading views

Read `/input/task.md`, `/input/case.json`, `$WORK/case_brief.md`, and the
`read/*.txt` files before annotating. Each reading line starts with the exact
paragraph ID. Copy quotes from these lines. If a paragraph is shown from a
derived ID (for example `derived:...`), the graph's evidence will be marked as
derived and must not be called a JATS/PDF page.

## 4. Reading and extraction method

### 4.1 Extract entities per paper

For each paper, make an entity census before writing JSON:

- researchers/authors and cited researchers;
- materials/samples/reagents/devices (is it a generic class or this paper's
  particular sample?);
- methods/algorithms/tools;
- tasks/benchmarks;
- metrics/measurements;
- study-specific conclusions;
- optional datasets/models/organisms/genes/diseases.

For each entity decide `type` and `scope` explicitly. Store at least one
`mentions` item with the exact paragraph ID and a short quote. A useful mention
usually includes the noun phrase and enough context to disambiguate it.

Do not create nodes for commonsense expansions that never occur in the paper.
Do not treat a cited study's model as this paper's model; if it is relevant,
record it with an appropriate type/attribution and evidence.

### 4.2 Extract relations from explicit sentences

For each candidate relation ask:

1. Does the paper actually **state** the relation, or do the objects merely
   cooccur?
2. Is it the authors' own claim or attributed to prior work/background?
3. What is the direction? For example "A outperformed B" is `A -> B
   OUTPERFORMS`, not the reverse, even if the graph later uses symmetric
   comparison edges.
4. What are the conditions (cohort, dataset, sample, metric, dose, timepoint,
   value)?
5. Does the quote state the relation, or only mention one endpoint? Anchor the
   relation to the sentence that does the work. If context is needed, add a
   second evidence item from the paragraph that supplies it.

Set `attribution`, `strength`, and `hedge` for every relation. Only
`strength=explicit` becomes an edge. `indirect`/`cooccurrence` are retained in
`excluded_relations` for audit. If you want to express uncertainty, add an
`uncertainties` entry rather than weakening the definition of "explicit".

Examples of what **not** to do:

- Cooccurrence of "accuracy" and "cohort" -> not an `ASSOCIATED_WITH` edge.
- "Previous studies reported X" -> `attribution=cited`; never `this_paper`.
- "X may improve Y" -> at least `hedge=hedged`; if it is only possible, not a
  direct result.
- "A was compared with B" -> `COMPARES_WITH`; "A outperformed B" ->
  `OUTPERFORMS`; do not infer the latter from the former.

### 4.3 Check the entity/relation schema

- Entity IDs are local to a paper; a reference is `(source_id, local_id)`.
- Relation subject/object must be entity local IDs in the same paper.
- The validator rejects self-relations, unknown types, missing evidence,
  invalid paragraph IDs, non-verbatim quotes, and mismatched `source_id`s.
- Entity/conclusion scope rules: conclusions must be `instance`; material
  instances must not be turned into shared concepts without evidence.
- `attributes` and `conditions` are free-form JSON values. Keep them compact
  and source-bound; do not merge numerical attributes into a cross-paper node.

## 5. Evidence binding and validation

An evidence object:

```json
{"source_id": "S1", "paragraph_id": "P3", "quote": "exact span", "surface": "optional exact phrase in the quote"}
```

- `paragraph_id` must exist for that source. Use the organization's ID.
- `quote` must be a contiguous substring after whitespace/Unicode-width
  normalization. Case and punctuation matter. The build prints the failing
  location; re-copy from the reading view.
- `surface` (when used) must itself occur in the quote.
- `locator_type=jats_paragraph_id` is set only for official IDs. A derived ID
  is marked `derived_paragraph_id` and should be avoided in this task.
- Evidence strength is a relation property, not an evidence-location property.
  A quote can support a cited claim; label the relation `attribution=cited`.
- The graph exports paragraph IDs, sections, quotes, and positions; it never
  fabricates a page number. For this package there are no PDF page locators.

## 6. Alignment and node identity

Cross-paper alignment is where most false facts enter a graph. Use this order:

1. **Shared persistent identifier** (RRID, accession, DOI for the same dataset,
   exact version + identifier, etc.) -> candidate for merge.
2. **Explicit identity statement** in text (for example "the same sample",
   "also known as", "identical to") -> merge with that quote.
3. **Abbreviation/alias definition** supported by a quote -> merge if it
   identifies the same kind/object.
4. **Exact normalized concept name** with the same type -> merge only for
   `concept` nodes, with a rationale.
5. **Manual review** -> only with evidence and rationale; do not use it to bypass
   instance rules.

For cross-paper **instance** entities, bases 1 or 2 are required. A shared
generic label (even an exact string) is not enough for a sample, dataset,
trained model, cohort, condition, or study-specific conclusion. If the papers
both say "study cohort", keep two nodes and record `do_not_merge` with both
papers' evidence. If uncertain, write `uncertain`; the pair stays unmerged.

Use `group_id` on merge alignments when you want stable node IDs and
readable outputs. The first merge alignment in a group determines the canonical
node; use one consistent `preferred_label` per group. Merging is transitive, so
the builder rejects a chain that puts a `do_not_merge` pair into one group, a
group with mixed types/scopes, conflicting identifiers, or different group IDs.

`build_report.json.alignment_candidates` lists cross-paper pairs that share
labels/identifiers but were not decided. Candidates are **not merged**. Decide
each pair explicitly as merge, do_not_merge, or uncertain. Absence of a
candidate is fine; do not invent a merge to make the graph look more connected.

## 7. Queries

At least 3 actual queries are required. A useful plan:

1. **Direct support**: `relation_check` between two named objects with a named
   relation and `max_hops=1` (or `2` to check indirect paths separately).
2. **Condition/value inspection**: `get_edges` on a merged concept node or on
   the paper-local method/metric with `source_id` and `relation` filters. This
   shows that concept alignment does not pool numbers.
3. **Provenance**: `node_evidence` or `get_edges` whose result includes the
   evidence list.
4. **Honest absence/direction/scope**: a `relation_check` in the opposite
   direction, a source-filtered query for a method not tested in one paper, or
   an `unsupported` query. Report `not_found` and its limitation instead of
   filling the gap.

The engine returns `status` (`answered`, `not_found`, `ambiguous`, `error`),
`answer`, supporting nodes/edges/paths, `evidence`, and `limitations`. It
resolves nodes by exact ID, label, alias, or compact punctuation variant. If a
label matches multiple nodes (for example two unmerged "study cohort" nodes),
the result is `ambiguous`; use an explicit node ID or a source filter. Do not
silently choose one.

Paths and neighbor traversals are source-consistent by default: every edge in a
path belongs to the same paper. Do not set `cross_source=true` to present a
graph path through a merged concept as a direct cross-paper claim. For real
cross-paper comparisons, query each paper separately and compare the returned
edges/conditions, or report an alignment/uncertainty decision.

## 8. Final result and the case output contract

Read the raw `output_contract` in `/input/case.json` and every instruction in
`/input/task.md`. The scripts detect common field shapes (`fields`, `required`,
`properties`, `artifact_contracts`, `outputs`, file-to-contract maps) and list
them in `case_profile.json.required_fields`, but detection is only a checklist.
You must fill the actual requested meaning.

Write `result_extra.json`:

```json
{
  "contract_fields": {
    "field_name": "actual value from the papers",
    "another_field": {"nested": "value"}
  },
  "status": "success|partial|cannot_determine|refused",
  "summary": "supported result plus scope",
  "limitations": ["genuine limits"],
  "unresolved_fields": []
}
```

`finalize` copies contract fields to the top level of `result.json`, adds
explicit `null` for fields not supplied, lists them under `unresolved_fields`,
and downgrades `success` to `partial` when anything objective is missing. The
status also becomes `partial` when:

- a manifest source is missing from the graph or has no annotated nodes;
- there are no explicit edges;
- fewer than 3 query results exist;
- a query result is `error` or `ambiguous`;
- `query_results.json.graph_sha256` is stale relative to the graph;
- a defined query has no result;
- required contract fields are missing or null.

`cannot_determine` is used when no usable graph/nodes exist. `refused` is only
for a case that should not be answered. An Agent's optimistic `success` never
overrides these checks.

`result.json` contains the full graph, queries, a unique evidence table,
sources, alignment ledger, uncertainties, conflicts, limitations, change log,
the input contract, and all contract fields. It is the primary deliverable.
`graph.json`, `nodes.jsonl`, `edges.jsonl`, and `query_results.json` are
supporting artifacts.

## 9. Error handling, partial work, and missing material

- **Missing file / unreadable material**: do not invent. Add `input_missing`
  or `parse_failure` uncertainty, use `partial`/`cannot_determine`, and keep
  whatever other material is available. If no graph can be built, use
  `build --allow-empty` and still produce a structured `result.json`; its
  status will be `cannot_determine`.
- **PDF-only papers**: bootstrap's automatic parser handles JSON and JATS XML.
  A PDF requires an external PDF text extraction step (or platform tool). If
  page text is used, label locators as page-based/derived, not JATS paragraph
  IDs. This is not silently converted.
- **Quote not found**: fix the quote from the reading view. Never delete the
  evidence object to pass the validator.
- **Ambiguous identity**: record `uncertain` with rationale. Do not use
  `manual_review` to force a merge without an identity quote/identifier.
- **Conflicting sources**: record a `conflict` with both evidence items and
  status `unresolved` (or `scope_difference` if conditions differ). Do not
  overwrite the conflicting value.
- **Query ambiguity/error**: use an explicit node ID, fix the query, or report
  the ambiguity honestly. Do not suppress it.
- **Build validation errors**: the CLI exits non-zero with all collected errors
  and writes the report. Fix annotations and rerun.

## 10. Incremental update and stable IDs

The current Skill focuses on one case build with an auditable alignment ledger.
It supports a limited incremental workflow:

- unmerged nodes have ID `<source_id>:<local_id>`;
- merged nodes use their `group_id` (or the first merge alignment ID);
- adding a new paper can be done by keeping existing annotations and adding the
  new source's annotation, then rebuilding;
- `build --previous-graph old_graph.json` preserves a previous node ID when the
  same member set still forms that node, and preserves edge IDs by local relation
  IDs.

It does not implement a versioned database, automatic conflict resolution, or
automatic retention of entire old subgraphs. For serious incremental work, keep
old `group_id`s/annotation files and record the changes in `change_log`.

## 11. Self-check

Run:

```bash
python3 -m unittest discover -s tests -v
python3 tests/run_selfcheck.py
python3 "$SKILL_DIR/scripts/lkg.py" validate --graph "$OUT/graph.json" \
  --normalized "$WORK/normalized" --result "$OUT/result.json"
```

The test suite covers metadata isolation, source-bound edges, evidence verbatim
checks, instance-overmerge rejection, contradictory decisions, query direction,
missing-contract downgrade, empty-graph honesty, and stable IDs. The package
self-check verifies resource limits and scans for credentials.

## 12. Known limitations

- Semantic truth of extraction is still a model judgment; the validator checks
  structure, location, and explicit evidence but cannot prove an interpretation.
- Automatic PDF parsing/page mapping is not implemented; this task's inputs are
  JSON/JATS.
- The toolkit exports JSON/JSONL, not RDF/OWL/Neo4j.
- Incremental behavior is a preservation convenience, not a full versioned
  knowledge-base system.
- The Skill is designed for the task's reading cases; it does not claim to model
  the domain or provide formal logical inference.
