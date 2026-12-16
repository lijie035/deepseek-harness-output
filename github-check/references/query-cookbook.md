# Query cookbook

Queries are JSON objects placed in `global.json` (the `queries` array) or in a
separate query file/directory:

```json
{
  "query_id": "Q1",
  "question": "Does the primary paper report that A outperforms B?",
  "operation": "relation_check",
  "params": {
    "from": "A",
    "to": "B",
    "relation": "OUTPERFORMS",
    "max_hops": 2
  }
}
```

Each result contains `query_id`, `question`, `operation`, `params`, `status`,
`answer`, supporting nodes/edges/paths, `evidence`, `limitations`, and
`elapsed_ms`. `not_found` means "not found in this graph", not "does not exist
in the literature". `ambiguous` means the reference matched more than one
distinct node; use an explicit node ID. `error` means the query itself is
malformed or used an unknown operation.

## Node references

Node parameters may be:
- an exact node ID, e.g. `"M:random_forest"` or `"S1:E5"`;
- an exact label, e.g. `"random forest"`;
- an alias, e.g. `"RF"`;
- a punctuation/space compact variant.

Matching is exact; it is not fuzzy semantic search. If a label occurs on two
nodes (for example two unmerged `"study cohort"` instances), prefer a source
filter or an explicit ID. Do not guess which node was intended.

## Operations

### `find_nodes`

Find nodes by label/alias substring and optional metadata filters.

| Param | Meaning |
|---|---|
| `text` | Substring/tokens to match against label, aliases, and ID (case-insensitive, punctuation-compacted) |
| `type` | Entity type filter |
| `scope` | `concept` or `instance` |
| `source_id` | Only nodes that have a paper-local member from this source |
| `limit` | Max nodes returned (default 50, max 200) |

Example:

```json
{"query_id":"Q5","question":"Which dataset did the primary paper use?","operation":"find_nodes","params":{"text":"study cohort","type":"dataset","source_id":"S1"}}
```

Result `nodes` are full node objects; `node_matches` lists all match IDs even if
the display list was limited. Substring matching can over-match; this is a
search operation, not proof of an identity.

### `node_evidence`

| Param | Meaning |
|---|---|
| `node` | Node ID, label, or alias |

Returns the full node and its mention/evidence list (source, paragraph, quote,
locator). Ambiguous labels are reported rather than resolved silently.

### `get_edges`

Filter graph edges. It does not perform path search.

| Param | Meaning |
|---|---|
| `subject` / `object` | Optional node reference(s) |
| `node` | Match an endpoint; combined with `direction` |
| `direction` | `out`, `in`, or `both` (default `both`) |
| `relation` | Relation type or list of types (accepts `types`/`type`) |
| `source_id` | Paper-local edge source |
| `attribution` / `attributions` | Filter `this_paper`, `cited`, `background`, `hypothesis`, `unknown` |
| `status` / `statuses` | Filter edge status such as `asserted`, `attributed`, `background`, `hypothesis` |

Example (values/conditions stay separate per paper):

```json
{"query_id":"Q4","question":"Which accuracy values are attached to random forest?","operation":"get_edges","params":{"subject":"random forest","relation":"MEASURES"}}
```

This returns two edges if the papers both measure accuracy, with distinct
`source_id` and `conditions`. It does not create a combined accuracy value.

### `neighbors`

Return a source-consistent neighborhood around a node.

| Param | Meaning |
|---|---|
| `node` | Starting node |
| `depth` | 1–3 (default 1) |
| `direction` | `out`, `in`, `both` |
| `relation` / `relation_types` | Optional type filter |
| `source_id` | Paper filter |
| `cross_source` | Default `false`; if `true`, traversal may switch papers at a shared node |

With the default, edges from multiple papers can appear around a merged
concept, but each path stays in one paper. Setting `cross_source=true` yields
synthesis-level paths and is marked in the result; do not report those as a
direct claim.

### `paths`

Search simple directed paths between two nodes. Symmetric relation types may
be traversed in either direction; other edges follow subject -> object.

| Param | Meaning |
|---|---|
| `from` / `to` | Node references |
| `max_hops` | 1–5 (default 3) |
| `relation` / `relation_types` | Optional type filter |
| `source_id` | Paper filter |
| `cross_source` | Default `false` (all edges in a path share a source) |

Each path reports its node/edge sequence, `hops`, `source_ids`, and
`cross_source`. A path of more than one hop is indirect and must not be written
as a direct assertion. By default no path can switch papers through a merged
concept.

### `relation_check`

Check whether a direct relation exists, and optionally whether an indirect
same-paper path exists.

| Param | Meaning |
|---|---|
| `from` / `to` | Node references |
| `relation` / `types` | Optional relation type filter |
| `max_hops` | Default 1; with >1, also searches paths of 2+ hops |
| `source_id` | Paper filter |
| `cross_source` | Default `false` |

Returned fields: `direct_edges`, `indirect_paths`, `nodes`, `edges`, evidence,
and limitations. Direct edges are explicit subject/object matches (or the
reverse only for a symmetric type). If no direct edge exists but a >1-hop path
does, the answer says so and adds a limitation; it is not a direct claim. If
neither exists, the result is `not_found` with a literature-absence caveat.

Use a reversed query to test direction. If the graph has
`gradient boosting -> random forest OUTPERFORMS`, then asking
`random forest -> gradient boosting` should be `not_found` (unless an actual
path supports it). Do not swap the endpoints to make an answer appear.

### `source_summary`

Give one source's metadata, paragraph count, nodes touching that source, edges,
and excluded relations.

```json
{"query_id":"Q7","operation":"source_summary","params":{"source_id":"S2"}}
```

### `relation_types`

List relation definitions (built-in plus any declared custom types) and the
types used in this graph.

### `stats`

Return graph stats and the evidence policy. Useful for a final check or for a
query that reports coverage.

### `unsupported`

Explicitly mark a question as unavailable, with a reason:

```json
{
  "query_id":"Q8",
  "question":"Do the two models share one training cohort?",
  "operation":"unsupported",
  "params": {
    "reason": "The inputs do not provide a shared-cohort identifier; the two cohort nodes are not merged."
  }
}
```

This returns `status: not_found` with `unsupported: true`. Use it only after
checking the graph; do not use it for a question that a real operation can answer.

## Interpreting status and limitations

- `answered`: at least one matching node/edge/path was found. Still inspect the
  evidence and conditions; a direct edge can be `attributed` to another paper
  rather than being this paper's own finding.
- `not_found`: no matching explicit evidence under the query constraints. The
  limitation explains that this is not proof of absence. Check:
  - relation direction and type;
  - source filter;
  - whether the question requires an indirect path;
  - whether the material truly reports it.
- `ambiguous`: multiple nodes match the label. The result lists candidates;
  choose an explicit node ID or a source filter; do not invent a merge.
- `error`: malformed query/operation. Fix and rerun.

## Good query sets for the two-paper cases

A strong minimum set:

1. Direct support: `relation_check` from a method/entity to a comparator with
   the named relation; direct edge + quote.
2. Cross-paper merged concept: `get_edges` (subject = merged concept, relation =
   `MEASURES` or `USES`) to show that each paper's values/conditions remain
   separate.
3. Same-name different object: `find_nodes` with a type and `source_id` filter,
   or `node_evidence` on one instance, showing the two instance nodes are
   distinct and why.
4. Absence/direction: `relation_check` in the reverse direction with
   `max_hops=2`, or a source-filtered query for a method not tested in one
   paper. Report `not_found` + limitation.
5. Provenance/coverage: `node_evidence` or `source_summary` to show source and
   paragraph locations.

Avoid a set of only repeated `find_nodes` calls. The task explicitly requires
queries with actual results, evidence, and uncertainty handling.
