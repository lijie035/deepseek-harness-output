"""Regression tests for the Literature Knowledge Graph Skill.

Run from anywhere:
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LKG = ROOT / "scripts" / "lkg.py"
INPUT = ROOT / "examples" / "toy" / "input"
ANNOTATIONS = ROOT / "examples" / "toy" / "annotations.json"
RESULT_EXTRA = ROOT / "examples" / "toy" / "result_extra.json"

sys.path.insert(0, str(ROOT / "scripts"))

from lkg_lib.ingest import extract_contract_field_names  # noqa: E402
from lkg_lib.finalize import finalize_result  # noqa: E402
from lkg_lib.schema import EvidenceIndex, load_normalized  # noqa: E402


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_cli(*args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(LKG), *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="lkg-test-")
        cls.base = Path(cls.tmp.name)
        cls.work = cls.base / "work"
        cls.out = cls.base / "output"
        cls.out.mkdir(parents=True)

        result = run_cli("bootstrap", "--input", str(INPUT), "--work", str(cls.work))
        if result.returncode != 0:
            raise AssertionError(f"bootstrap failed: {result.stdout}\n{result.stderr}")
        result = run_cli(
            "build",
            "--annotations", str(ANNOTATIONS),
            "--normalized", str(cls.work / "normalized"),
            "--out", str(cls.out / "graph.json"),
            "--report", str(cls.work / "build_report.json"),
            "--export-dir", str(cls.out),
        )
        if result.returncode != 0:
            raise AssertionError(f"build failed: {result.stdout}\n{result.stderr}")
        result = run_cli(
            "query",
            "--graph", str(cls.out / "graph.json"),
            "--queries", str(ANNOTATIONS),
            "--out", str(cls.out / "query_results.json"),
        )
        if result.returncode != 0:
            raise AssertionError(f"query failed: {result.stdout}\n{result.stderr}")
        result = run_cli(
            "finalize",
            "--graph", str(cls.out / "graph.json"),
            "--query-results", str(cls.out / "query_results.json"),
            "--normalized", str(cls.work / "normalized"),
            "--extra", str(RESULT_EXTRA),
            "--out", str(cls.out / "result.json"),
            "--report", str(cls.work / "finalize_report.json"),
        )
        if result.returncode != 0:
            raise AssertionError(f"finalize failed: {result.stdout}\n{result.stderr}")

        cls.sources = read_json(cls.work / "normalized" / "sources.json")
        cls.paragraphs = [
            json.loads(line)
            for line in (cls.work / "normalized" / "paragraphs.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        cls.graph = read_json(cls.out / "graph.json")
        cls.query_results = read_json(cls.out / "query_results.json")
        cls.result = read_json(cls.out / "result.json")
        cls.build_report = read_json(cls.work / "build_report.json")
        cls.case_profile = read_json(cls.work / "normalized" / "case_profile.json")
        cls.evidence_index = EvidenceIndex(cls.sources, cls.paragraphs)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    # -- input normalization ---------------------------------------------
    def test_metadata_isolation(self) -> None:
        by_id = {s["source_id"]: s for s in self.sources}
        self.assertEqual(set(by_id), {"S1", "S2"})
        self.assertEqual(by_id["S1"]["doi"], "10.5555/lkg.demo.primary")
        self.assertEqual(by_id["S2"]["doi"], "10.5555/lkg.demo.secondary")
        self.assertNotEqual(by_id["S1"]["title"], by_id["S2"]["title"])
        self.assertNotIn("A Synthetic Benchmark", by_id["S2"]["title"])
        # The aggregate material.json root metadata belongs only to S1.
        material = read_json(INPUT / "material.json")
        self.assertEqual(material["doi"], by_id["S1"]["doi"])
        self.assertEqual(material["title"], by_id["S1"]["title"])
        self.assertEqual(material["authors"], by_id["S1"]["authors"])
        self.assertNotEqual(material["title"], by_id["S2"]["title"])
        self.assertEqual(by_id["S1"]["paragraph_count"], 5)
        self.assertEqual(by_id["S2"]["paragraph_count"], 4)
        self.assertEqual(by_id["S1"]["derived_paragraph_ids"], 0)
        self.assertEqual(by_id["S2"]["derived_paragraph_ids"], 0)
        self.assertTrue(by_id["S1"]["license"])
        self.assertTrue(by_id["S2"]["hashes"])

    def test_contract_extraction(self) -> None:
        names, mode = extract_contract_field_names(self.case_profile["output_contract"])
        self.assertEqual(names, ["main_result", "evidence_map", "query_answers"])
        self.assertEqual(mode, "explicit")
        names, mode = extract_contract_field_names(
            {"artifact_contracts": {"result.json": {"required": ["a", "b"], "schema": "s"}}}
        )
        self.assertEqual(names, ["a", "b"])
        self.assertEqual(mode, "explicit")
        names, mode = extract_contract_field_names(["Every result must have an answer", "evidence"])
        self.assertEqual(names, [])

    def test_split_scaffold_and_annotation_directory(self) -> None:
        split = self.base / "split-annotations"
        result = run_cli(
            "scaffold",
            "--normalized", str(self.work / "normalized"),
            "--out", str(split),
            "--split",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        combined = read_json(ANNOTATIONS)
        paper_by_source = {p["source_id"]: p for p in combined["papers"]}
        for path in split.glob("*.json"):
            part = read_json(path)
            if part.get("source_id") in paper_by_source:
                src = paper_by_source[part["source_id"]]
                part["entities"] = src["entities"]
                part["relations"] = src["relations"]
                write_json(path, part)
        global_path = split / "global.json"
        global_part = read_json(global_path)
        for key in ("alignments", "queries", "uncertainties", "conflicts", "change_log"):
            global_part[key] = combined[key]
        write_json(global_path, global_part)

        out = self.base / "split-graph.json"
        result = run_cli(
            "build",
            "--annotations", str(split),
            "--normalized", str(self.work / "normalized"),
            "--out", str(out),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        graph = read_json(out)
        self.assertEqual(graph["stats"]["node_count"], 11)
        self.assertEqual(graph["stats"]["edge_count"], 13)
        self.assertEqual(graph["stats"]["excluded_relation_count"], 2)
        self.assertEqual(len(graph["alignment"]["do_not_merge"]), 1)

        qout = self.base / "split-query.json"
        result = run_cli(
            "query",
            "--graph", str(out),
            "--queries", str(split),
            "--out", str(qout),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(read_json(qout)["execution"]["query_count"], 6)

    # -- graph assembly ---------------------------------------------------
    def test_graph_structure_and_scoping(self) -> None:
        self.assertEqual(len(self.graph["nodes"]), 11)
        self.assertEqual(len(self.graph["edges"]), 13)
        self.assertEqual(self.graph["stats"]["excluded_relation_count"], 2)
        self.assertEqual(self.graph["stats"]["merged_node_count"], 3)
        self.assertEqual(self.graph["stats"]["non_merge_alignment_count"], 1)

        nodes = {n["id"]: n for n in self.graph["nodes"]}
        self.assertIn("M:random_forest", nodes)
        self.assertEqual(nodes["M:random_forest"]["source_ids"], ["S1", "S2"])
        self.assertEqual(nodes["M:random_forest"]["type"], "method")
        self.assertEqual(nodes["M:random_forest"]["scope"], "concept")
        # The two study cohorts must stay separate instance nodes.
        self.assertIn("S1:E5", nodes)
        self.assertIn("S2:E5", nodes)
        self.assertEqual(nodes["S1:E5"]["label"], "study cohort")
        self.assertEqual(nodes["S2:E5"]["label"], "study cohort")
        self.assertEqual(nodes["S1:E5"]["source_ids"], ["S1"])
        self.assertEqual(nodes["S2:E5"]["source_ids"], ["S2"])
        rm = self.graph["alignment"]
        self.assertEqual(len(rm["merges"]), 3)
        self.assertEqual(rm["do_not_merge"][0]["alignment_id"], "A4")
        self.assertEqual(rm["do_not_merge"][0]["basis"], "same_name_different_object")

    def test_edges_are_source_bound_and_explicit(self) -> None:
        edges = {e["id"]: e for e in self.graph["edges"]}
        self.assertNotIn("S1:R7", edges)
        self.assertNotIn("S2:R8", edges)
        excluded = {e["id"]: e for e in self.graph["excluded_relations"]}
        self.assertIn("S1:R7", excluded)
        self.assertIn("S2:R8", excluded)
        self.assertIn("cooccurrence", excluded["S1:R7"]["reason"])
        self.assertEqual(edges["S1:R5"]["status"], "attributed")
        self.assertEqual(edges["S1:R5"]["claim_owner"], "previous studies")
        self.assertEqual(edges["S1:R3"]["status"], "asserted")
        nodes = {n["id"]: n for n in self.graph["nodes"]}
        for e in self.graph["edges"]:
            self.assertEqual(e["strength"], "explicit")
            for role in ("subject", "object"):
                n = nodes[e[role]]
                self.assertTrue(
                    any(str(r["source_id"]) == e["source_id"] for r in n["member_refs"]),
                    f"edge {e['id']} endpoint {role} is not paper-local",
                )
            self.assertTrue(e["evidence"])
            for ev in e["evidence"]:
                self.assertEqual(ev["source_id"], e["source_id"])
                self.assertEqual(ev["locator_type"], "jats_paragraph_id")
                self.assertNotIn("page", ev)

    # -- queries ----------------------------------------------------------
    def test_queries_reflect_direction_conditions_and_absence(self) -> None:
        results = {q["query_id"]: q for q in self.query_results["results"]}
        self.assertEqual(results["Q1"]["status"], "answered")
        self.assertEqual(len(results["Q1"]["direct_edges"]), 1)
        self.assertEqual(results["Q2"]["status"], "answered")
        self.assertEqual(results["Q2"]["direct_edges"][0]["source_id"], "S2")
        # Reversed direction: gradient boosting outperforms random forest, not vice versa.
        self.assertEqual(results["Q3"]["status"], "not_found")
        self.assertTrue(results["Q3"]["limitations"])
        q4 = results["Q4"]
        self.assertEqual(q4["status"], "answered")
        self.assertEqual(len(q4["edges"]), 2)
        values = sorted(
            (e["conditions"] or {}).get("value") for e in q4["edges"]
        )
        self.assertEqual(values, [0.79, 0.82])
        self.assertEqual({e["source_id"] for e in q4["edges"]}, {"S1", "S2"})
        q5 = results["Q5"]
        self.assertEqual([n["id"] for n in q5["nodes"]], ["S1:E5"])
        q6 = results["Q6"]
        self.assertGreaterEqual(len(q6["evidence"]), 6)
        self.assertEqual({e["source_id"] for e in q6["evidence"]}, {"S1", "S2"})

    # -- finalize and validation -----------------------------------------
    def test_final_result_and_contract_fields(self) -> None:
        self.assertEqual(self.result["case_id"], "synthetic-kg-demo")
        self.assertEqual(self.result["status"], "success")
        self.assertEqual(self.result["status_zh"], "成功")
        self.assertEqual(self.result["unresolved_fields"], [])
        for field in self.case_profile["required_fields"]:
            self.assertIn(field, self.result)
            self.assertIsNotNone(self.result[field])
        extra = read_json(RESULT_EXTRA)
        self.assertEqual(self.result["main_result"], extra["contract_fields"]["main_result"])
        self.assertEqual(len(self.result["queries"]), 6)
        self.assertEqual(len(self.result["graph"]["nodes"]), 11)
        self.assertEqual(self.result["sources"][0]["source_id"], "S1")
        self.assertEqual(self.result["sources"][1]["source_id"], "S2")
        self.assertNotEqual(
            self.result["sources"][0]["title"],
            self.result["sources"][1]["title"],
        )
        self.assertGreater(len(self.result["evidence"]["items"]), 0)
        self.assertTrue(all(ev["locator_type"] == "jats_paragraph_id" for ev in self.result["evidence"]["items"]))
        self.assertTrue(any(item["status"] == "not_found" for item in self.result["queries"]))

    def test_validate_cli(self) -> None:
        result = run_cli(
            "validate",
            "--graph", str(self.out / "graph.json"),
            "--result", str(self.out / "result.json"),
            "--normalized", str(self.work / "normalized"),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["ok"])
        self.assertTrue(report["graph"]["ok"])
        self.assertTrue(report["result"]["ok"])

    def test_missing_contract_fields_downgrade_to_partial(self) -> None:
        tmp_out = self.base / "no_extra_result.json"
        result = run_cli(
            "finalize",
            "--graph", str(self.out / "graph.json"),
            "--query-results", str(self.out / "query_results.json"),
            "--normalized", str(self.work / "normalized"),
            "--out", str(tmp_out),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = read_json(tmp_out)
        self.assertEqual(data["status"], "partial")
        self.assertFalse(data["unresolved_fields"] == [])
        for field in self.case_profile["required_fields"]:
            self.assertIn(field, data)
            self.assertIsNone(data[field])

    def test_success_claim_without_queries_stays_partial(self) -> None:
        tmp_out = self.base / "no_queries_result.json"
        result = run_cli(
            "finalize",
            "--graph", str(self.out / "graph.json"),
            "--normalized", str(self.work / "normalized"),
            "--extra", str(RESULT_EXTRA),
            "--out", str(tmp_out),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = read_json(tmp_out)
        self.assertEqual(data["status"], "partial")
        self.assertIn("objective", data["status_reason"].lower())

    # -- adversarial / invalid annotations --------------------------------
    def test_invalid_quote_is_rejected(self) -> None:
        bad = read_json(ANNOTATIONS)
        # Change a quoted number so it no longer occurs in S1 P3.
        changed = False
        for paper in bad["papers"]:
            for ent in paper["entities"]:
                for mention in ent.get("mentions") or []:
                    if "0.82" in mention.get("quote", ""):
                        mention["quote"] = mention["quote"].replace("0.82", "0.83")
                        changed = True
                        break
                if changed:
                    break
            if changed:
                break
        self.assertTrue(changed)
        ann_path = self.base / "bad_quote.json"
        write_json(ann_path, bad)
        out = self.base / "bad_quote_graph.json"
        report = self.base / "bad_quote_report.json"
        result = run_cli(
            "build",
            "--annotations", str(ann_path),
            "--normalized", str(self.work / "normalized"),
            "--out", str(out),
            "--report", str(report),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("verbatim substring", result.stdout + result.stderr)
        self.assertFalse(out.exists())
        self.assertTrue(report.exists())

    def test_cross_paper_instance_merge_with_generic_label_is_rejected(self) -> None:
        bad = read_json(ANNOTATIONS)
        bad["alignments"] = [a for a in bad["alignments"] if a["alignment_id"] != "A4"]
        bad["alignments"].append({
            "alignment_id": "A4",
            "decision": "merge",
            "members": [
                {"source_id": "S1", "local_id": "E5"},
                {"source_id": "S2", "local_id": "E5"},
            ],
            "basis": "exact_name",
            "rationale": "Test: generic label equality is not enough for instances.",
            "evidence": [
                {"source_id": "S1", "paragraph_id": "P1", "quote": "We used a private cohort of 40 participants"}
            ],
        })
        ann_path = self.base / "bad_instance_merge.json"
        write_json(ann_path, bad)
        out = self.base / "bad_instance_graph.json"
        result = run_cli(
            "build",
            "--annotations", str(ann_path),
            "--normalized", str(self.work / "normalized"),
            "--out", str(out),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("cross-paper instance merges", result.stdout + result.stderr)
        self.assertFalse(out.exists())

    def test_contradictory_alignment_decisions_are_rejected(self) -> None:
        bad = read_json(ANNOTATIONS)
        bad["alignments"].append({
            "alignment_id": "A5",
            "decision": "merge",
            "members": [
                {"source_id": "S1", "local_id": "E5"},
                {"source_id": "S2", "local_id": "E5"},
            ],
            "basis": "explicit_identity_in_text",
            "rationale": "Deliberately contradictory with A4.",
            "evidence": [
                {"source_id": "S2", "paragraph_id": "Q4", "quote": "the samples and training data are not the same"}
            ],
        })
        ann_path = self.base / "bad_conflict.json"
        write_json(ann_path, bad)
        out = self.base / "bad_conflict_graph.json"
        result = run_cli(
            "build",
            "--annotations", str(ann_path),
            "--normalized", str(self.work / "normalized"),
            "--out", str(out),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Conflicting alignment decisions", result.stdout + result.stderr)
        self.assertFalse(out.exists())

    def test_alignment_candidates_are_reported_when_undecided(self) -> None:
        candidate = read_json(ANNOTATIONS)
        candidate["alignments"] = [a for a in candidate["alignments"] if a["alignment_id"] != "A4"]
        ann_path = self.base / "candidate_annotation.json"
        write_json(ann_path, candidate)
        out = self.base / "candidate_graph.json"
        report = self.base / "candidate_report.json"
        result = run_cli(
            "build",
            "--annotations", str(ann_path),
            "--normalized", str(self.work / "normalized"),
            "--out", str(out),
            "--report", str(report),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rep = read_json(report)
        self.assertGreaterEqual(rep["alignment_candidate_count"], 1)
        matches = [
            c for c in rep["alignment_candidates"]
            if {c["left"]["local_id"], c["right"]["local_id"]} == {"E5"}
            and {c["left"]["source_id"], c["right"]["source_id"]} == {"S1", "S2"}
        ]
        self.assertEqual(len(matches), 1)
        self.assertFalse(matches[0]["safe_to_merge_without_review"])
        self.assertIn("shared persistent identifier", matches[0]["requires"])

    def test_allow_empty_path_keeps_status_honest(self) -> None:
        ann_path = self.base / "empty_annotation.json"
        write_json(ann_path, {
            "schema_version": "lkg-analysis/1.0",
            "case_id": "synthetic-kg-demo",
            "papers": [],
            "queries": [],
        })
        out = self.base / "empty_graph.json"
        report = self.base / "empty_report.json"
        result = run_cli(
            "build",
            "--annotations", str(ann_path),
            "--normalized", str(self.work / "normalized"),
            "--out", str(out),
            "--report", str(report),
            "--allow-empty",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        graph = read_json(out)
        self.assertEqual(graph["nodes"], [])
        self.assertEqual(graph["edges"], [])
        self.assertEqual(read_json(report)["stage"], "built_empty")
        final = self.base / "empty_result.json"
        result = run_cli(
            "finalize",
            "--graph", str(out),
            "--normalized", str(self.work / "normalized"),
            "--extra", str(RESULT_EXTRA),
            "--out", str(final),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = read_json(final)
        self.assertEqual(data["status"], "cannot_determine")
        self.assertIn("no nodes", data["status_reason"].lower())

    def test_missing_manifest_source_prevents_success(self) -> None:
        profile = dict(self.case_profile)
        profile["expected_source_ids"] = ["S1", "S2", "S3-missing"]
        extra = read_json(RESULT_EXTRA)
        data, report = finalize_result(
            self.graph,
            self.query_results,
            profile,
            extra=extra,
        )
        self.assertEqual(data["status"], "partial")
        self.assertIn("S3-missing", data["status_reason"])
        self.assertIn("missing from the graph", data["status_reason"])

    def test_previous_graph_keeps_node_and_edge_ids(self) -> None:
        out = self.base / "incremental_graph.json"
        result = run_cli(
            "build",
            "--annotations", str(ANNOTATIONS),
            "--normalized", str(self.work / "normalized"),
            "--out", str(out),
            "--previous-graph", str(self.out / "graph.json"),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        graph = read_json(out)
        self.assertEqual(
            {n["id"] for n in graph["nodes"]},
            {n["id"] for n in self.graph["nodes"]},
        )
        self.assertEqual(
            {e["id"] for e in graph["edges"]},
            {e["id"] for e in self.graph["edges"]},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
