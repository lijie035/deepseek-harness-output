# Entity and relation vocabulary

The validator normalizes case/space/hyphen variants before checking these
values. If you need a domain relation not listed here, declare it in
`relation_types` with a `description` and `symmetric` flag; do not silently
reuse a different core relation.

## Entity types

| Type | Use for | Typical scope |
|---|---|---|
| `researcher` | A person, author, or cited researcher | `instance` |
| `material` | Material, sample, substance, cell line, reagent, device | `instance` for a particular sample; `concept` for a material class explicitly discussed as a class |
| `method` | Method, assay, algorithm, technique, tool, procedure | `concept` |
| `task` | Task, benchmark, question, or evaluation setup | `concept` |
| `metric` | Metric, measurement, or evaluation criterion | `concept` |
| `conclusion` | Study-specific finding or claim | **must be `instance`** |
| `dataset` | Dataset or data resource | `instance` (a named shared dataset can use a persistent identifier) |
| `model` | Computational/statistical/experimental model | `instance` for a trained/specific model; `concept` only for a model class |
| `organism` | Organism or species | `instance` or `concept` as appropriate |
| `gene_protein` | Gene, protein, molecular entity | `concept` for the molecule type; `instance` for a specific construct/variant |
| `disease` | Disease or disorder | `concept` normally |
| `other` | Another real scientific object; explain in `notes` | set explicitly |

### `scope` matters more than the type name

- **`concept`** means a reusable type/name (for example "random forest" as an
  algorithm, "accuracy" as a metric name, or "sleep-stage classification" as a
  task). Two papers' concepts may be aligned on explicit terminology evidence,
  but their values, datasets, and conditions remain separate.
- **`instance`** means one particular object tied to a paper/experiment (a
  cohort, a trained model, a dataset, a sample, a specific conclusion). Never
  merge two instances across papers just because their labels match. Use a
  shared persistent identifier (for example an RRID/accession/DOI) or an
  explicit identity statement in the text.

Aliases/abbreviations belong on the entity, with the surface evidence in
`mentions`. Each mention has:

```json
{"paragraph_id": "P1", "quote": "exact span copied from the paragraph", "surface": "exact form in the quote"}
```

`surface` is optional, but if present it must occur in the quote. The entity's
name or an alias should occur in at least one of its quotes; the validator warns
otherwise because a name that never appears is likely a commonsense completion.

## Core relations

| Relation | Direction | Meaning |
|---|---|---|
| `USES` | subject -> object | Subject uses object (tool, method, material, dataset, model) |
| `MEASURES` | subject -> object | Subject measures/reports object as a metric |
| `EVALUATES` | subject -> object | Subject evaluates/benchmarks object |
| `COMPARES_WITH` | symmetric | Explicit comparison between subject and object |
| `OUTPERFORMS` | subject -> object | Subject performs better than object under the stated conditions |
| `IMPROVES` | subject -> object | Subject improves object/outcome |
| `REDUCES` | subject -> object | Subject reduces object/outcome |
| `INCREASES` | subject -> object | Subject increases object/outcome |
| `INHIBITS` | subject -> object | Subject inhibits object |
| `ACTIVATES` | subject -> object | Subject activates object |
| `TARGETS` | subject -> object | Subject targets object |
| `TREATS` | subject -> object | Subject treats object |
| `PREDICTS` | subject -> object | Subject predicts object |
| `APPLIES_TO` | subject -> object | Method/model/finding applies to a task, material, population, or condition |
| `ASSOCIATED_WITH` | symmetric | Explicitly reported association; not causation unless stated |
| `SUPPORTS` | subject -> object | Finding/claim supports a conclusion |
| `CONTRADICTS` | symmetric | Source explicitly states a contradiction/conflicting result |
| `INSTANCE_OF` | subject -> object | Paper-local instance is an instance of a concept/class |
| `PART_OF` | subject -> object | Subject is part of object |
| `PRODUCES` | subject -> object | Subject produces object |
| `CHARACTERIZES` | subject -> object | Subject characterizes/assesses object |
| `REPORTS` | subject -> object | Subject reports object (for example a study reports a conclusion) |
| `HAS_CONDITION` | subject -> object | Subject is associated with an explicit experimental condition |

`direction="symmetric"` is stored on edges whose type is symmetric. Symmetric
edges may be traversed in either direction by `paths`/`relation_check`; every
other edge is followed subject -> object. Always preserve the relation's actual
direction from the sentence even for a symmetric type.

## Custom relation types

Declare a domain relation once:

```json
{
  "relation_types": {
    "DOPES": {"description": "Subject introduces a dopant into the object material.", "symmetric": false}
  }
}
```

The validator records the definition in `graph.json.relation_types` and query
outputs. Custom types need the same explicit evidence rules as core types.

## Relation fields

```json
{
  "local_id": "R7",
  "predicate": "OUTPERFORMS",
  "subject": "E1",
  "object": "E4",
  "attribution": "this_paper",
  "attributed_to": null,
  "strength": "explicit",
  "hedge": "none",
  "confidence": "high",
  "conditions": {"cohort": "public cohort", "metric": "accuracy", "values": {"RF": 0.79, "GB": 0.81}},
  "evidence": [
    {"paragraph_id": "Q3", "quote": "gradient boosting reached an accuracy of 0.81 and therefore outperformed random forest"}
  ]
}
```

- `subject`/`object` are entity `local_id`s within the same source. Entity
  names/aliases are accepted only when uniquely resolvable; prefer local IDs.
- `conditions` is a string or JSON object. Use it for cohort, sample, setting,
  metric, dose, timepoint, dataset, and numeric values. Keep conditions on the
  source-specific edge. Do not move a value to a merged concept node.
- Multiple evidence objects are allowed. Use two paragraphs if a claim needs
  both the result and its context.

### Attribution

| Value | Meaning | Edge status |
|---|---|---|
| `this_paper` | The authors assert this relation as their own claim/finding | `asserted` (or `hedged`/`hypothesis` depending on hedge) |
| `cited` | The authors attribute it to another work/researcher; set `attributed_to` when named | `attributed` |
| `background` | Presented as general background, not a result of this study | `background` |
| `hypothesis` | Proposed as hypothesis/speculation | `hypothesis` |
| `unknown` | Attribution is not clear | `unclear` |

### Strength

| Value | Admission |
|---|---|
| `explicit` | The quote actually states the relation. **Only this becomes an edge.** |
| `indirect` | Inferred/implied rather than stated. Kept in `excluded_relations` for audit. |
| `cooccurrence` | The objects merely occur together. Kept out of edges. |

Do not label an inferential relation `explicit` just to admit it. If the
sentence says "may", "suggests", or "we hypothesize", use `hedge` and/or
`hypothesis` attribution; if it is a previous-study claim, use `cited` and name
the attributed source when possible.

### Hedge and confidence

- `hedge`: `none`, `hedged`, `speculative`, `counterfactual`.
- `confidence`: optional `high`, `medium`, `low` — this is an extraction
  confidence, not a benchmark score.

## Alignment basis values

Use these values in `alignments[].basis`:

- Merge: `exact_name`, `shared_alias`, `abbreviation_definition`,
  `alias_definition`, `shared_identifier`, `explicit_identity_in_text`,
  `manual_review`, `other`.
- Do not merge: `same_name_different_object`, `different_scope`,
  `different_identifiers`, `context_conflict`, `other`.
- Uncertain: `insufficient_evidence`, `ambiguous_alias`, `possible_identity`,
  `other`.

A merge of two different entity **types** or mixing `concept` and `instance`
scopes is rejected. The same pair cannot be both merged and kept separate.
For cross-paper instances, `basis=exact_name`/`shared_alias` alone is rejected.
A merge with basis `abbreviation_definition`/`alias_definition`/
`explicit_identity_in_text` requires an identity quote; `manual_review`/`other`
also need context evidence. Identifier conflicts (same key, different values)
block a merge.

For each decision, include a concise `rationale`. `preferred_label` (optional)
must be an existing member label/alias; `group_id` (optional) pins the canonical
node ID and makes later incremental builds stable.

## Uncertainty and conflict vocabularies

`uncertainties[].type`: `not_reported`, `cannot_determine`, `ambiguous`,
`conflict`, `unresolved_identity`, `no_direct_evidence`, `input_missing`,
`parse_failure`, `other`.

`conflicts[].status`: `unresolved`, `resolved`, `scope_difference`,
`not_a_conflict`.

Use `scope_difference` for apparent numeric/result differences caused by
different cohorts, samples, datasets, or conditions. Do not call them a
contradiction. Use `unresolved` only for a real source conflict that remains
unresolved, with both passages as evidence.

## Query operations

`find_nodes`, `node_evidence`, `get_edges`, `neighbors`, `paths`,
`relation_check`, `source_summary`, `relation_types`, `stats`, `unsupported`.
Details and examples are in `query-cookbook.md`.
