# Synthetic example task (NOT an official fixed case)

This directory is a deliberately small **synthetic** two-paper example used to test
and illustrate the Literature Knowledge Graph Skill. Its papers, authors, DOIs,
numbers, and findings are fictional and must not be cited as real research.

Your task in this demo:

1. Read both papers and identify the methods, task, metric, dataset, and claims.
2. Build an evidence-bound graph using only JATS paragraph IDs (`P1`..., `Q1`...).
3. Keep paper-local conditions and samples separate. Record any cross-paper
   alignment decision, including a decision **not to merge** the two "study
   cohort" entities.
4. Execute at least 3 real queries, including one query whose answer is not a
   direct edge (demonstrating that "not found in the graph" is reported honestly).

Output contract fields for this demo: `main_result`, `evidence_map`,
`query_answers`. Put the full required value for each in `result.json` (the
finalize helper can copy them from `result_extra.json`).

This is an illustrative example. The actual evaluation cases are supplied by the
platform and must be read from `/input`, not answered from this file.
