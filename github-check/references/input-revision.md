# Task-specific input revision (two independent papers)

This page records the constraints that matter most for the current Reading-15
input revision. It is subordinate to the actual `/input/task.md` and
`/input/case.json`; if those files differ, follow them and record the difference.

## What the input package means

| File | Role | How to use it |
|---|---|---|
| `corpus-manifest.json` | Authoritative source registry: source IDs, DOI, authors, license, hashes, often file names | Map each paper to its own `source_id`; use its DOI/title/authors/license verbatim. |
| `material.json` | Aggregated paragraph index across papers | Treat its root title/DOI/authors as metadata for the **first** paper only. Read each paragraph's own `source_id` and `paragraph_id`. |
| `primary-material.json` | Original/first paper representation | Keep its own metadata and paragraph IDs. Do not use it to label the second paper. |
| `secondary-material.json` | Independent second paper | Use its own metadata and paragraph IDs. Never reuse the first paper's DOI/title/authors. |
| `*-publisher.xml` | Publisher/JATS XML, available for checking | May be used to verify paragraph text/IDs; linearized text may differ slightly from JSON. It is not a source of invented pages or images. |

The two papers are **independent literature**, not two formats of one paper.
Two representations of the same paper (for example `P1` in both
`primary-material.json` and `primary-publisher.xml`) are the same paper; they
are never cross-paper evidence.

## Evidence locations

- Positions are organization-provided **JATS paragraph IDs** (such as `P1`,
  `Q1`) from the paragraph index. Use those exact IDs.
- This package has **no PDF page numbers**. Do not create a page number and do
  not call your own generated page "the original PDF page".
- Inline formulas and super/subscripts may be linearized in the input text. Use
  the supplied XML to check interpretation if needed, but do not reconstruct
  visual layout, figure values, image pixel values, supplementary attachments,
  or underlying clinical/experimental data that are not present.
- Evidence is a **short verbatim quote** from the paragraph. The validator
  normalizes only whitespace and Unicode width; it errors on any other change.
- If a paragraph has no official ID, bootstrap creates a `derived:` ID and marks
  it `official_paragraph_id=false`. Such a locator is not a JATS ID; report it
  as derived.

## Graph boundaries

1. Keep both papers in **one graph** and keep each node/edge's source(s).
2. Every edge belongs to exactly one `source_id`; its subject and object must
   have paper-local members from that same paper. There are no synthesized
   cross-paper edges.
3. At least **3 actual queries** must be executed. Each query result must
   include its status, answer, supporting subgraph/evidence, and limitations.
   A `not_found` result is legitimate and must not be dressed up as a fact.
4. Record cross-paper identity decisions:
   - concept candidates with their rationale/evidence;
   - explicit `do_not_merge` for same-name different objects or different
     scopes;
   - `uncertain` when identity cannot be resolved.
   Do not force an alias to merge merely because the strings are equal.
5. **A shared generic term is not a shared instance.** Equal names for a
   method/material term, model, dataset, cohort, condition, or study-specific
   conclusion do not mean the two papers used the same physical sample,
   trained model, dataset, experimental condition, or population. Keep such
   objects as separate `instance` nodes unless a shared persistent identifier
   or explicit identity statement supports a merge.
6. Never pool conditions, samples, or numeric results from two papers into one
   conclusion. Keep values on the paper-local edge's `conditions` and report
   apparent differences as scope differences rather than contradictions.
7. Distinguish the authors' own assertion from cited/background/hypothesis
   claims. Use `attribution`, `attributed_to`, `hedge`, and `strength`.

## Metadata isolation checklist

Before building, check `normalized/sources.json` and `bootstrap_report.json`:

- [ ] Each source's title, DOI, authors, and license come from that source's
      manifest record (or its own container), not from a shared wrapper.
- [ ] The second source does not repeat the first paper's DOI/title/authors.
- [ ] Each section list, paragraph ID, and paragraph text is in the intended
      source.
- [ ] If mapping is unresolved, use `--source-map` and re-run bootstrap rather
      than editing paper metadata by hand.

## Expected output shape

`/app/output/result.json` must carry:

- the original input `case_id`;
- all fields required by the case's `output_contract`;
- the graph/queries/evidence and the alignment/uncertainty/change ledger;
- an honest `status` (`success`, `partial`, `cannot_determine`, or `refused`)
  and limitations.

Do not place precomputed official-case answers, credentials, or API keys in the
Skill or its outputs. The three fixed cases are supplied by the platform; the
Skill must work from the actual files.
