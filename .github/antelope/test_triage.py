"""Tests for triage.py: python3 -m unittest discover -s .github/antelope"""

import contextlib
import io
import json
import pathlib
import tempfile
import unittest

import triage


def finding(root, kind="self-deadlock", family="deadlock", line_hash="h1", state=None, n=0):
    return {
        "root_id": root, "family": family, "kind": kind, "detail": "m",
        "location": f"k::f{n}", "line_hash": line_hash, "baseline_state": state,
        "locations": [{"role": "acquire", "function": "k::f",
                       "at": {"file": "src/a.rs", "line": 9, "col": 14}}],
        "witness": ["k::f takes m holding m"],
    }


def verdict(root, v="TRUE_POSITIVE", reason="reachable", conf="high"):
    return {"root_id": root, "verdict": v, "reason": reason, "confidence": conf,
            "duplicate_of": None, "summary": "s", "witness_or_refuter": "w",
            "evidence": [{"at": "src/a.rs:9", "snippet": "m.lock()"}], "follow_up": "f"}


class TriageTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def run_plan(self, findings, cache=None, **kw):
        (self.dir / "report.json").write_text(json.dumps({"findings": findings}))
        args = ["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                "--batch-size", str(kw.get("batch_size", 2))]
        if cache:
            (self.dir / "cache.json").write_text(json.dumps(cache))
            args += ["--cache", str(self.dir / "cache.json")]
        if "max_roots" in kw:
            args += ["--max-roots", str(kw["max_roots"])]
        triage.main(args)
        return json.loads((self.dir / "plan" / "plan.json").read_text())

    def run_rank(self, findings, verdicts_by_batch):
        for batch, vs in verdicts_by_batch.items():
            d = self.dir / "verdicts" / batch
            d.mkdir(parents=True, exist_ok=True)
            (d / "verdicts.json").write_text(json.dumps(vs))
        triage.main(["rank", "--report", str(self.dir / "report.json"),
                     "--plan", str(self.dir / "plan" / "plan.json"),
                     "--verdicts", str(self.dir / "verdicts"), "--out", str(self.dir / "out")])
        return json.loads((self.dir / "out" / "ranked.json").read_text())

    def test_plan_batches_new_roots_first(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B", state="new"), finding("ANT-R-C")]
        p = self.run_plan(fs)
        self.assertEqual([b["batch"] for b in p["batches"]], ["b001", "b002"])
        self.assertEqual(p["batches"][0]["roots"][0], "ANT-R-B", "new roots are judged first")
        self.assertEqual([b["lane"] for b in p["batches"]], [0, 1])
        batch = json.loads((self.dir / "plan" / "batches" / "b001.json").read_text())
        self.assertTrue(batch["roots"][0]["new_in_this_change"])
        self.assertIn("src/a.rs:9 acquire in k::f", batch["roots"][0]["occurrences"][0]["operations"][0])

    def test_cached_verdicts_skip_triage_until_the_code_changes(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B")]
        self.run_plan(fs)
        self.run_rank(fs, {"b001": [verdict("ANT-R-A"), verdict("ANT-R-B", "BENIGN", "idempotent")]})
        cache = json.loads((self.dir / "out" / "cache.json").read_text())
        self.assertEqual(len(cache["verdicts"]), 2)
        again = self.run_plan(fs, cache=cache)
        self.assertEqual(again["batches"], [], "unchanged roots reuse their verdicts")
        changed = [finding("ANT-R-A", line_hash="h2"), finding("ANT-R-B")]
        again = self.run_plan(changed, cache=cache)
        self.assertEqual([r for b in again["batches"] for r in b["roots"]], ["ANT-R-A"])

    def test_rank_orders_by_urgency_and_validates(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B", state="new"), finding("ANT-R-C"), finding("ANT-R-D")]
        self.run_plan(fs, batch_size=4)
        bad = verdict("ANT-R-D", "TRUE_POSITIVE", "not-a-reason")
        stray = verdict("ANT-R-ZZZ")
        ranked = self.run_rank(fs, {"b001": [
            verdict("ANT-R-A", "FP_ANTELOPE", "alias-conflation"),
            verdict("ANT-R-B", "TRUE_POSITIVE", "reachable", "medium"),
            verdict("ANT-R-C", "UNKNOWN", "needs-runtime", "low"),
            bad, stray]})
        order = [r["root_id"] for r in ranked["roots"]]
        self.assertEqual(order, ["ANT-R-B", "ANT-R-C", "ANT-R-D", "ANT-R-A"])
        tiers = {r["root_id"]: r["tier"] for r in ranked["roots"]}
        self.assertEqual(tiers, {"ANT-R-B": "act", "ANT-R-C": "review",
                                 "ANT-R-D": "pending", "ANT-R-A": "noise"})
        self.assertTrue(any("invalid verdict" in p for p in ranked["problems"]))
        self.assertTrue(any("not in the batch" in p for p in ranked["problems"]))

    def test_missing_batch_is_reported_and_roots_stay_untriaged(self):
        fs = [finding("ANT-R-A")]
        self.run_plan(fs)
        ranked = self.run_rank(fs, {})
        self.assertIsNone(ranked["roots"][0]["verdict"])
        self.assertEqual(ranked["roots"][0]["tier"], "pending")
        self.assertTrue(any("not run" in p for p in ranked["problems"]))

    def test_failed_agents_are_reported_not_ranked_as_needing_review(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B")]
        self.run_plan(fs)
        failed = {"verdicts": [],
                  "error": "Error: Auto is unavailable for this account; choose a concrete model"}
        ranked = self.run_rank(fs, {"b001": failed})
        self.assertEqual({r["tier"] for r in ranked["roots"]}, {"pending"})
        status = json.loads((self.dir / "out" / "status.json").read_text())
        self.assertTrue(status["failed"])
        self.assertIn("Auto is unavailable", status["first_error"])
        md = (self.dir / "out" / "comment.md").read_text()
        self.assertIn("Agent triage failed", md)
        self.assertIn("Auto is unavailable", md)
        self.assertNotIn("Needs a human", md)
        self.assertEqual(md.count("root causes ("), 1, "the summary line appears once")

    def test_caches_from_several_runs_are_merged(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B")]
        self.run_plan(fs)
        self.run_rank(fs, {"b001": [verdict("ANT-R-A")]})
        first = json.loads((self.dir / "out" / "cache.json").read_text())
        self.run_rank(fs, {"b001": [verdict("ANT-R-B", "BENIGN", "idempotent")]})
        second = json.loads((self.dir / "out" / "cache.json").read_text())
        (self.dir / "c1.json").write_text(json.dumps(first))
        (self.dir / "c2.json").write_text(json.dumps(second))
        (self.dir / "report.json").write_text(json.dumps({"findings": fs}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--cache", str(self.dir / "c2.json"), "--cache", str(self.dir / "c1.json")])
        merged = json.loads((self.dir / "plan" / "plan.json").read_text())
        self.assertEqual(merged["batches"], [], "verdicts from both runs are reused")
        self.assertEqual(set(merged["cached"]), {"ANT-R-A", "ANT-R-B"})

    def test_capped_runs_take_new_then_severe_roots_first(self):
        fs = [finding("ANT-R-1", kind="compound-atomicity", family="atomicity"),
              finding("ANT-R-2"),
              finding("ANT-R-3", kind="dangling-acquire", family="ordering", state="new")]
        p = self.run_plan(fs, max_roots=2, batch_size=5)
        self.assertEqual(p["batches"][0]["roots"], ["ANT-R-3", "ANT-R-2"])

    def test_markdown_neutralizes_untrusted_text(self):
        fs = [finding("ANT-R-A")]
        self.run_plan(fs)
        evil = verdict("ANT-R-A")
        evil["summary"] = "ping @someone <img src=x> | break\nline"
        self.run_rank(fs, {"b001": [evil]})
        md = (self.dir / "out" / "comment.md").read_text()
        self.assertNotIn("@someone", md)
        self.assertNotIn("<img", md)
        self.assertIn("\\| break line", md)

    def test_short_function_names(self):
        cases = {
            "litebox_shim_linux::syscalls::mm::<impl Task<Platform>>::do_mmap_file": "Task::do_mmap_file",
            "litebox::net::Network::<Platform>::accept": "Network::accept",
            "litebox::<fs::overlay::Overlay<Platform> as fs::backend::Backend>::chmod": "Overlay::chmod",
            "litebox_shim_linux::Task::<Platform>::do_syscall": "Task::do_syscall",
            "k::f": "k::f",
            "main": "main",
        }
        for full, short in cases.items():
            self.assertEqual(triage.short_fn(full), short, full)

    def test_excluded_kinds_are_not_triaged_and_shown_apart(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B", kind="compound-atomicity", family="atomicity")]
        (self.dir / "report.json").write_text(json.dumps({"findings": fs}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--exclude-kinds", "compound-atomicity"])
        p = json.loads((self.dir / "plan" / "plan.json").read_text())
        self.assertEqual([r for b in p["batches"] for r in b["roots"]], ["ANT-R-A"])
        self.assertEqual(p["excluded"], ["ANT-R-B"])
        ranked = self.run_rank(fs, {"b001": [verdict("ANT-R-A")]})
        tiers = {r["root_id"]: r["tier"] for r in ranked["roots"]}
        self.assertEqual(tiers, {"ANT-R-A": "act", "ANT-R-B": "excluded"})
        self.assertIn("Excluded from triage (1)", (self.dir / "out" / "comment.md").read_text())

    def test_dismissed_roots_are_ranked_with_the_rest(self):
        fs = [finding("ANT-R-A", state="new", n=1), finding("ANT-R-A", state="new", n=2),
              finding("ANT-R-B", kind="dangling-acquire", family="ordering"),
              finding("ANT-R-C")]
        self.run_plan(fs, batch_size=5)
        ranked = self.run_rank(fs, {"b001": [
            verdict("ANT-R-A", "FP_ANTELOPE", "alias-conflation", "low"),
            verdict("ANT-R-B", "TRUE_POSITIVE", "reachable", "low"),
            verdict("ANT-R-C", "FP_ANTELOPE", "alias-conflation", "high")]})
        order = [r["root_id"] for r in ranked["roots"]]
        self.assertEqual(order, ["ANT-R-A", "ANT-R-B", "ANT-R-C"],
                         "a doubtful dismissal of a new deadlock outranks a weak minor defect")
        md = (self.dir / "out" / "comment.md").read_text()
        table = md.split("### Triaged root causes (3)")[1]
        self.assertNotIn("<details>", table.split("ANT-R-C")[0], "dismissals are not collapsed")
        self.assertIn("Analyzer noise: FP_ANTELOPE (high, alias-conflation)", md)

    def run_review(self, verdicts, diff, existing=None, source=None):
        ranked = {"roots": [{"root_id": v["root_id"], "kind": "self-deadlock", "detail": "m",
                             "verdict": v} for v in verdicts]}
        (self.dir / "ranked.json").write_text(json.dumps(ranked))
        (self.dir / "report.json").write_text(json.dumps({"findings": [finding("ANT-R-A")]}))
        (self.dir / "pr.diff").write_text(diff)
        args = ["review", "--ranked", str(self.dir / "ranked.json"),
                "--report", str(self.dir / "report.json"), "--diff", str(self.dir / "pr.diff"),
                "--sha", "abc", "--repo", "o/r", "--out", str(self.dir / "review.json")]
        if existing is not None:
            (self.dir / "existing.json").write_text(json.dumps(existing))
            args += ["--existing", str(self.dir / "existing.json")]
        if source:
            args += ["--source", str(source)]
        triage.main(args)
        return json.loads((self.dir / "review.json").read_text())

    def test_true_positives_are_placed_on_the_changed_code(self):
        diff = ("+++ b/src/a.rs\n@@ -1,0 +5,2 @@\n+let g = m.lock();\n+io();\n"
                "+++ b/src/b.rs\n@@ -1,0 +40,1 @@\n+x();\n"
                "+++ b/src/big.rs\n")
        src = self.dir / "src"
        (src / "src").mkdir(parents=True)
        (src / "src" / "a.rs").write_text("\n" * 4 + "let g = m.lock();\nio();\n")
        tp = lambda root, at, snip="": {**verdict(root), "evidence": [{"at": at, "snippet": snip}]}
        r = self.run_review([
            tp("ANT-R-A", "src/a.rs:3", "let g = m.lock();"),  # cited 2 lines off
            tp("ANT-R-B", "src/b.rs:45"),                       # just outside the diff
            tp("ANT-R-C", "src/big.rs:7"),                      # file without a patch
            tp("ANT-R-D", "src/other.rs:1"),                    # not in the pull request
            verdict("ANT-R-E", "FP_ANTELOPE", "alias-conflation"),
            tp("ANT-R-F", "src/a.rs:5", "let g = m.lock();"),   # already commented
        ], diff, existing=["<!-- antelope:ANT-R-F -->\nold"], source=src)
        got = {c["root_id"]: (c["path"], c.get("line") or c.get("subject_type")) for c in r["comments"]}
        self.assertEqual(got, {"ANT-R-A": ("src/a.rs", 5), "ANT-R-B": ("src/b.rs", 40),
                               "ANT-R-C": ("src/big.rs", "file")})
        self.assertEqual(r["unplaced"], ["ANT-R-D"])
        by = {c["root_id"]: c["body"] for c in r["comments"]}
        self.assertIn("<!-- antelope:ANT-R-A -->", by["ANT-R-A"])
        self.assertIn("(https://github.com/o/r/blob/abc/src/a.rs#L5)", by["ANT-R-A"])
        self.assertIn("defect is at line 45", by["ANT-R-B"])

    def test_diff_content_is_never_a_header(self):
        d = triage.parse_diff("+++ b/a.rs\n@@ -1,1 +1,2 @@\n one\n+++ x\n+++ b/c.rs\n")
        self.assertEqual(d, {"a.rs": {1: "one", 2: "++ x"}, "c.rs": {}})

    def test_only_listed_families_are_triaged(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B", kind="dangling-acquire", family="ordering")]
        (self.dir / "report.json").write_text(json.dumps({"findings": fs}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--families", "deadlock"])
        p = json.loads((self.dir / "plan" / "plan.json").read_text())
        self.assertEqual([r for b in p["batches"] for r in b["roots"]], ["ANT-R-A"])
        self.assertEqual(p["excluded"], ["ANT-R-B"])

    def test_batches_carry_the_code_to_judge(self):
        src = self.dir / "src"
        (src / "src").mkdir(parents=True)
        (src / "src" / "a.rs").write_text(
            "fn f(&self) {\n    let g = self.m.lock();\n    self.helper();\n}\n\n"
            "fn helper(&self) {\n    let h = self.m.lock();\n}\n\n"
            "#[test]\nfn uses_lock() {\n    let t = s.m.lock();\n}\n\n"
            "fn unrelated() {\n    other();\n}\n")
        f = finding("ANT-R-A")
        f["locations"] = [{"role": "function", "function": "k::f", "resolution": "function",
                           "at": {"file": "src/a.rs", "line": 1, "col": 1}}]
        (self.dir / "report.json").write_text(json.dumps({"findings": [f]}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--source", str(src)])
        root = json.loads((self.dir / "plan" / "batches" / "b001.json").read_text())["roots"][0]
        got = {s["function"]: s["code"] for s in root["source"]}
        self.assertEqual(set(got), {"f", "helper"}, "cited site, then the lock's other taker")
        self.assertIn(">>   2|     let g = self.m.lock();", got["f"])
        self.assertIn(">>   7|     let h = self.m.lock();", got["helper"])

    def test_kind_order_decides_which_roots_go_first(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B"),
              finding("ANT-R-C", kind="recursive-read-lock"),
              finding("ANT-R-D", kind="recursive-read-lock", state="new")]
        (self.dir / "report.json").write_text(json.dumps({"findings": fs}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--batch-size", "1", "--max-roots", "3",
                     "--kind-order", "recursive-read-lock,self-deadlock"])
        p = json.loads((self.dir / "plan" / "plan.json").read_text())
        self.assertEqual([b["roots"][0] for b in p["batches"]], ["ANT-R-D", "ANT-R-C", "ANT-R-A"],
                         "new first, then listed kinds in order")

    def test_untriaged_new_roots_are_counted(self):
        fs = [finding("ANT-R-A", state="new"), finding("ANT-R-B", state="new"), finding("ANT-R-C"),
              finding("ANT-R-D", kind="dangling-acquire", family="ordering", state="new")]
        (self.dir / "report.json").write_text(json.dumps({"findings": fs}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--batch-size", "1", "--families", "deadlock"])
        self.run_rank(fs, {"b001": [verdict("ANT-R-A")]})
        status = json.loads((self.dir / "out" / "status.json").read_text())
        self.assertEqual((status["untriaged_new"], status["excluded_new"]), (1, 1),
                         "B is new and untriaged; D is new but of an excluded family")
        self.assertIn("1 root causes new in this change are not triaged yet",
                      (self.dir / "out" / "comment.md").read_text())

    def plan_with_source(self, f, code):
        src = self.dir / "src"
        (src / "src").mkdir(parents=True)
        (src / "src" / "a.rs").write_text(code)
        (self.dir / "report.json").write_text(json.dumps({"findings": [f]}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--source", str(src)])
        return json.loads((self.dir / "plan" / "batches" / "b001.json").read_text())["roots"][0]["source"]

    def test_an_atomic_is_shown_with_its_other_accesses(self):
        f = finding("ANT-R-A", kind="dangling-acquire", family="ordering")
        f["detail"] = "k::Entry::done"
        f["locations"][0]["at"]["line"] = 2
        source = self.plan_with_source(
            f, "fn wait(&self) {\n    self.done.load(Acquire);\n}\n\n"
               "fn wake(&self) {\n    self.done\n        .store(true, Relaxed);\n}\n\n"
               "fn unrelated(&self) {\n    self.done();\n}\n")
        self.assertEqual([s["function"] for s in source], ["wait", "wake"])
        self.assertIn(">>   6|     self.done", source[1]["code"])

    def test_a_split_shows_the_splitting_function_first(self):
        f = finding("ANT-R-A", kind="compound-atomicity", family="atomicity")
        f["detail"], f["location"] = "self.map", "k::open ∥ k::put"
        at = lambda line: {"file": "src/a.rs", "line": line, "col": 1}
        f["locations"] = [
            {"role": "acquire", "function": "k::has", "step": "k::open", "at": at(2), "via": [at(10)]},
            {"role": "acquire", "function": "k::put", "step": "k::open", "at": at(6), "via": [at(11)]}]
        source = self.plan_with_source(
            f, "fn has(&self) {\n    self.map.lock().read();\n}\n\n"
               "fn put(&self) {\n    self.map.lock().write();\n}\n\n"
               "fn open(&self) {\n    if !self.has() {\n        self.put();\n    }\n}\n")
        self.assertEqual(source[0]["function"], "open")
        self.assertIn(">>  10|", source[0]["code"])
        self.assertIn(">>  11|", source[0]["code"])

    def test_verdicts_of_an_unranked_run_are_recovered(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B"), finding("ANT-R-C")]
        self.run_plan(fs, batch_size=1)
        old_plan = str(self.dir / "plan" / "plan.json")
        for batch, vs in {"b001": [verdict("ANT-R-A")], "b002": []}.items():
            d = self.dir / "late" / batch
            d.mkdir(parents=True)
            (d / "verdicts.json").write_text(json.dumps({"verdicts": vs}))
        cache = self.dir / "recovered.json"
        triage.main(["recover", "--plan", old_plan, "--verdicts", str(self.dir / "late"),
                     "--out", str(cache)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            triage.main(["recover", "--plan", old_plan, "--cache", str(cache)])
        self.assertEqual(out.getvalue().split(), ["b002", "b003"], "what is known is not looked up again")
        changed = [finding("ANT-R-A"), finding("ANT-R-B"), finding("ANT-R-C")]
        again = self.run_plan(changed, cache=json.loads(cache.read_text()), batch_size=1)
        self.assertEqual([r for b in again["batches"] for r in b["roots"]], ["ANT-R-B", "ANT-R-C"])

    def test_partial_triage_is_ranked_and_kept(self):
        fs = [finding("ANT-R-A"), finding("ANT-R-B"), finding("ANT-R-C")]
        self.run_plan(fs, batch_size=1)
        self.run_rank(fs, {"b001": {"verdicts": [verdict("ANT-R-A")]},
                           "b002": {"verdicts": [], "error": "quota exceeded"}})
        out = self.dir / "out"
        self.assertEqual(len(json.loads((out / "cache.json").read_text())["verdicts"]), 1)
        self.assertFalse(json.loads((out / "status.json").read_text())["failed"])
        summary = (out / "summary.md").read_text()
        self.assertIn("1 of 3 agents returned a verdict", summary)
        self.assertIn("quota exceeded", summary)

    def test_rows_link_to_the_code(self):
        fs = [finding("ANT-R-A")]
        (self.dir / "report.json").write_text(json.dumps({"findings": fs}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--context", json.dumps({"sha": "abc123"})])
        d = self.dir / "verdicts" / "b001"
        d.mkdir(parents=True)
        (d / "verdicts.json").write_text(json.dumps([verdict("ANT-R-A", "UNKNOWN", "needs-runtime", "low")]))
        triage.main(["rank", "--report", str(self.dir / "report.json"),
                     "--plan", str(self.dir / "plan" / "plan.json"), "--verdicts", str(self.dir / "verdicts"),
                     "--out", str(self.dir / "out"), "--repo", "o/r"])
        md = (self.dir / "out" / "comment.md").read_text()
        self.assertIn("](https://github.com/o/r/blob/abc123/src/a.rs#L9)", md, "Where links to the line")
        self.assertIn("Code: [a.rs:9](https://github.com/o/r/blob/abc123/src/a.rs#L9)", md,
                      "the verdict's evidence is linked")

    def test_evidence_ranges_link_and_missing_evidence_is_marked(self):
        self.assertEqual(triage.cited("./src/a.rs:9-12"), ("src/a.rs", 9, 12))
        self.assertEqual(triage.cited("src/a.rs:9:14"), ("src/a.rs", 9, None))
        self.assertIsNone(triage.cited("../etc/passwd:1"))
        self.assertIsNone(triage.cited("the lock in foo()"))
        fs = [finding("ANT-R-A"), finding("ANT-R-B", line_hash="h2")]
        (self.dir / "report.json").write_text(json.dumps({"findings": fs}))
        triage.main(["plan", "--report", str(self.dir / "report.json"), "--out", str(self.dir / "plan"),
                     "--batch-size", "2", "--context", json.dumps({"sha": "abc123"})])
        ranged = verdict("ANT-R-A")
        ranged["evidence"] = [{"at": "src/fs/resolver.rs:1204-1229", "snippet": "x"}]
        bare = verdict("ANT-R-B", "UNKNOWN", "needs-runtime", "low")
        bare["evidence"] = [{"at": "somewhere in k::f", "snippet": "x"}]
        d = self.dir / "verdicts" / "b001"
        d.mkdir(parents=True)
        (d / "verdicts.json").write_text(json.dumps([ranged, bare]))
        triage.main(["rank", "--report", str(self.dir / "report.json"),
                     "--plan", str(self.dir / "plan" / "plan.json"), "--verdicts", str(self.dir / "verdicts"),
                     "--out", str(self.dir / "out"), "--repo", "o/r"])
        md = (self.dir / "out" / "comment.md").read_text()
        self.assertIn("[resolver.rs:1204-1229](https://github.com/o/r/blob/abc123/"
                      "src/fs/resolver.rs#L1204-L1229)", md)
        row = next(l for l in md.splitlines() if "ANT-R-B" in l)
        self.assertIn("_No code cited._", row)

    def test_cap_limits_agents_per_run(self):
        fs = [finding(f"ANT-R-{i}") for i in range(5)]
        p = self.run_plan(fs, max_roots=3)
        self.assertEqual(sum(len(b["roots"]) for b in p["batches"]), 3)
        self.assertEqual(len(p["skipped"]), 2)


if __name__ == "__main__":
    unittest.main()
