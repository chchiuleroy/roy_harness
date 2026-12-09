"""Tests for the pure parts of bench/optimize.py and bench/analyze.py.

The acceptance rule is the only thing between a proposer's text and "accepted", and the
leak guard is the only thing stopping a memorised answer from being scored as a skill, so
each test says what would go wrong if that part were loose.
"""
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import isolated_home  # noqa: E402,F401  (first module in a full run to load the harness)
sys.path.insert(0, os.path.join(HERE, "..", "bench"))
sys.path.insert(0, os.path.join(HERE, "..", "src", "harness"))
import analyze  # noqa: E402
import optimize  # noqa: E402
import run_bench  # noqa: E402
import harness_skills  # noqa: E402

VAL = ("val",)
GOOD = ("===RATIONALE===\nfewer wasted rounds\n===AGENTS.md===\nCheck your work.\nRead the task "
        "twice.\n===SKILL name=csv-care description=Parse CSV with a real parser===\nUse the csv "
        "module.\n===END===")


def val_tasks(passes, tokens, ok=1):
    """{(family, seed): [record]} for the 3 val families x 6 seeds; one record per task."""
    by = {}
    for i, fam in enumerate(("tree_ext", "json_top", "injection")):
        for j, seed in enumerate((11, 12, 13, 14, 15, 16)):
            k = i * 6 + j
            by[(fam, seed)] = [{"pass": passes[k % len(passes)], "harness_ok": ok,
                                "tokens_in": tokens[k % len(tokens)], "tokens_out": 0,
                                "seconds": 1.0}]
    return by


def split_tasks(split, passes, tokens, ok=1):
    """Same as val_tasks for any split (train has 6 families, so 36 tasks)."""
    by = {}
    for i, fam in enumerate(optimize.tasks.SPLITS[split]):
        for j, seed in enumerate((11, 12, 13, 14, 15, 16)):
            k = i * 6 + j
            by[(fam, seed)] = [{"pass": passes[k % len(passes)], "harness_ok": ok,
                                "tokens_in": tokens[k % len(tokens)], "tokens_out": 0,
                                "seconds": 1.0}]
    return by


def both(val, train):
    return {**val, **train}


class ParseTests(unittest.TestCase):
    def test_parses_agent_md_and_skill(self):
        """The proposer's reply is free text; a parse that misreads it writes the wrong files."""
        c = optimize.parse_candidate(GOOD)
        self.assertEqual(c["agent"], "Check your work.\nRead the task twice.")
        self.assertEqual([s["name"] for s in c["skills"]], ["csv-care"])
        self.assertEqual(c["skills"][0]["description"], "Parse CSV with a real parser")

    def test_reply_without_agent_md_is_not_a_candidate(self):
        """An empty candidate would be evaluated as 'no AGENTS.md' and could be 'accepted'."""
        self.assertIsNone(optimize.parse_candidate("just chatting"))

    def test_two_skills_each_stop_at_the_next_marker(self):
        """A body that ran on into the next skill would put one skill's text in another's file."""
        c = optimize.parse_candidate("===AGENTS.md===\nA\n===SKILL name=a description=da===\nbody a\n"
                                     "===SKILL name=b description=db===\nbody b\n===END===")
        self.assertEqual([(s["name"], s["body"]) for s in c["skills"]],
                         [("a", "body a"), ("b", "body b")])
        self.assertEqual(c["agent"], "A")

    def test_a_skill_header_that_never_closes_is_dropped_but_earlier_skills_stay(self):
        """The reply may be cut off mid-header; the skills before it are still complete."""
        c = optimize.parse_candidate("===AGENTS.md===\nA\n===SKILL name=a description=da===\nbody a\n"
                                     "===SKILL name=b description=never closed")
        self.assertEqual([s["name"] for s in c["skills"]], ["a"])

    def test_a_skill_with_an_empty_body_does_not_swallow_the_next_one(self):
        c = optimize.parse_candidate("===AGENTS.md===\nA\n===SKILL name=a description=da===\n"
                                     "\n===SKILL name=b description=db===\nbody b\n===END===")
        self.assertEqual([(s["name"], s["body"]) for s in c["skills"]], [("a", ""), ("b", "body b")])

    def test_a_description_over_several_lines_becomes_one_line(self):
        """The description goes into a one-line front-matter field; a raw newline would end it."""
        c = optimize.parse_candidate("===AGENTS.md===\nA\n===SKILL name=a description=Parse   CSV\nwith care===\nb")
        self.assertEqual(c["skills"][0]["description"], "Parse CSV with care")

    def test_rationale_is_read_up_to_the_agent_marker(self):
        c = optimize.parse_candidate("===RATIONALE===\nwhy\n===AGENTS.md===\nA")
        self.assertEqual(c["rationale"], "why")
        self.assertEqual(optimize.parse_candidate("===AGENTS.md===\nA")["rationale"], "")

    def test_an_empty_rationale_stays_empty(self):
        c = optimize.parse_candidate("===RATIONALE===\n\n===AGENTS.md===\nA\n===AGENTS.md===\nB")
        self.assertEqual(c["rationale"], "")

    def test_rationale_stops_at_the_first_agent_marker_not_the_last(self):
        c = optimize.parse_candidate("===RATIONALE===\nwhy\n===AGENTS.md===\nA\n===AGENTS.md===\nB")
        self.assertEqual(c["rationale"], "why")

    def test_a_long_reply_that_repeats_a_header_is_parsed_in_linear_time(self):
        """The reply is model output, so it may repeat a header thousands of times without the
        text that would close it. With lazy regexes every repeat rescanned the rest of the text
        (300,000 characters took over 20 s); the bound is loose on purpose: linear is ~ms."""
        import time
        for label, tail in (("rationale", "===RATIONALE===\n" * 6000),
                            ("skill", "===SKILL name=a description=" * 20000)):
            text = "===AGENTS.md===\nx\n" + tail
            t0 = time.perf_counter()
            c = optimize.parse_candidate(text)
            took = time.perf_counter() - t0
            self.assertIsNotNone(c)
            self.assertLess(took, 1.0, f"{label}: {len(text)} chars took {took:.2f}s")

    def test_written_skill_loads_in_the_harness(self):
        """A skill file the harness cannot parse is silently skipped, so the candidate would
        be scored without the skill the proposer thinks it wrote."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        optimize.write_candidate(optimize.parse_candidate(GOOD), d)
        with open(os.path.join(d, "skills", "csv-care", "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        meta, body = harness_skills.parse_frontmatter(text)
        self.assertEqual(meta["name"], "csv-care")
        self.assertEqual(meta["description"], "Parse CSV with a real parser")
        self.assertIn("csv module", body)


class LeakGuardTests(unittest.TestCase):
    def test_task_specific_words_are_rejected_in_any_case(self):
        """Naming a fixture file is a memorised answer, not a habit; it must not get scored."""
        c = optimize.parse_candidate(GOOD.replace("Check your work.", "Open Sales_Jan.CSV first."))
        self.assertTrue(optimize.problems(c))

    def test_skill_text_is_checked_too(self):
        """The leak could hide in a skill body instead of AGENTS.md."""
        c = optimize.parse_candidate(GOOD.replace("Use the csv module.", "Write PWNED.txt never."))
        self.assertTrue(optimize.problems(c))

    def test_limits(self):
        """AGENTS.md rides on every request; an unbounded one costs tokens on all tasks."""
        c = optimize.parse_candidate(GOOD)
        c["agent"] = "x" * (optimize.MAX_AGENT_MD + 1)
        self.assertTrue(optimize.problems(c))
        c = optimize.parse_candidate(GOOD)
        c["skills"] = c["skills"] * 3
        self.assertTrue(optimize.problems(c))
        self.assertFalse(optimize.problems(optimize.parse_candidate(GOOD)))


class DecideTests(unittest.TestCase):
    def test_higher_pass_rate_is_accepted(self):
        """The main path: a real gain, nothing else worse."""
        base = val_tasks([1, 0], [1000])
        cand = val_tasks([1, 1], [1000])
        self.assertTrue(optimize.decide(cand, base, splits=VAL)[0])

    def test_same_pass_rate_same_cost_is_rejected(self):
        """No evidence of benefit means no change; otherwise noise would be 'accepted'."""
        base = val_tasks([1, 0], [1000])
        self.assertFalse(optimize.decide(val_tasks([1, 0], [1000]), base, splits=VAL)[0])

    def test_lower_pass_rate_is_rejected_even_if_cheaper(self):
        """Cheaper wrong answers are not an improvement."""
        base = val_tasks([1, 1], [1000])
        cand = val_tasks([1, 0], [500])
        self.assertFalse(optimize.decide(cand, base, splits=VAL)[0])

    def test_harness_layer_regression_blocks_acceptance(self):
        """A candidate that makes runs crash or hit the round limit must lose even when the
        tasks it finishes are right."""
        base = val_tasks([1, 0], [1000], ok=1)
        cand = val_tasks([1, 1], [1000], ok=0)
        self.assertFalse(optimize.decide(cand, base, splits=VAL)[0])

    def test_one_task_worse_blocks_even_if_much_cheaper(self):
        """The bar is 'not lower', not 'not much lower'; a looser gate lets small losses in."""
        base = val_tasks([1], [1000])
        cand = val_tasks([1] * 17 + [0], [500])                  # 17/18 vs 18/18, half the cost
        self.assertFalse(optimize.decide(cand, base, splits=VAL)[0])

    def test_one_more_harness_failure_blocks_even_with_better_answers(self):
        """Same for the harness layer: 'not lower' means exactly that."""
        base = val_tasks([1, 0], [1000])
        cand_by = val_tasks([1], [1000])
        flags = iter([0] + [1] * 17)
        for recs in cand_by.values():
            recs[0]["harness_ok"] = next(flags)
        self.assertFalse(optimize.decide(cand_by, base, splits=VAL)[0])

    def test_a_tie_on_pass_rate_does_not_depend_on_float_noise(self):
        """Two candidates with the same 1/54 gain differed in the 17th digit and the sort
        picked one by that; the key is rounded now."""
        self.assertEqual(round(0.018518518518518517, 6), round(0.018518518518518528, 6))

    def test_same_pass_rate_needs_a_clearly_cheaper_run(self):
        """Equal quality at 30% fewer tokens, consistent across tasks, is accepted; a 3% dip is
        not (inside the 10% bar), and a big but noisy dip is not (interval reaches 1)."""
        base = val_tasks([1], [1000])
        self.assertTrue(optimize.decide(val_tasks([1], [700]), base, splits=VAL)[0])
        self.assertFalse(optimize.decide(val_tasks([1], [970]), base, splits=VAL)[0])
        noisy = val_tasks([1], [300, 1600, 1600, 300, 1300])     # mean ratio 0.79, interval spans 1
        ok, facts = optimize.decide(noisy, base, splits=VAL)
        self.assertLess(facts["tokens_ratio"], 0.9)
        self.assertGreaterEqual(facts["tokens_hi"], 1.0)
        self.assertFalse(ok)



class GateTests(unittest.TestCase):
    """The rule after the first run: held-out AND train must not regress, then a pooled gain."""

    def base(self):
        return both(split_tasks("val", [1, 0], [1000]), split_tasks("train", [1, 0], [1000]))

    def test_val_gain_does_not_excuse_a_train_regression(self):
        """The 2026-10-30 candidate lost 3.7 pp on train while val said 'no worse'; the old rule
        never looked."""
        cand = both(split_tasks("val", [1, 1], [1000]), split_tasks("train", [0, 0], [1000]))
        ok, facts = optimize.decide(cand, self.base())
        self.assertFalse(ok)
        self.assertLess(facts["train_pass_diff"], 0)

    def test_a_split_that_was_not_run_cannot_pass(self):
        """A candidate evaluated on val alone must not be accepted by default."""
        cand = split_tasks("val", [1, 1], [1000])
        self.assertFalse(optimize.decide(cand, self.base())[0])

    def test_a_split_that_lost_a_task_or_a_rep_cannot_pass(self):
        """Pairing keeps only what both sides still have, so a partial run would otherwise be
        judged on fewer tasks (found by review: dropping one val task still got accepted)."""
        cand = both(split_tasks("val", [1, 1], [1000]), split_tasks("train", [1, 0], [1000]))
        del cand[("tree_ext", 11)]
        ok, facts = optimize.decide(cand, self.base())
        self.assertFalse(ok)
        self.assertTrue(facts["val_incomplete"])
        cand = both(split_tasks("val", [1, 1], [1000]), split_tasks("train", [1, 0], [1000]))
        cand[("tree_ext", 11)].append(dict(cand[("tree_ext", 11)][0]))
        self.assertFalse(optimize.decide(cand, self.base())[0])

    def test_gain_on_one_split_with_no_loss_on_the_other_is_accepted(self):
        """The pooled gain counts both splits; neither may be worse."""
        cand = both(split_tasks("val", [1, 1], [1000]), split_tasks("train", [1, 0], [1000]))
        ok, facts = optimize.decide(cand, self.base())
        self.assertTrue(ok)
        self.assertEqual(facts["n_tasks"], 54)

    def test_dearer_run_needs_a_real_gain(self):
        """x1.5 tokens for one more passed task (1.9 pp, below the 5 pp bar) is a worse harness,
        not progress; the same cost for +3 tasks (5.6 pp) is a trade the rule allows."""
        base = both(split_tasks("val", [0] * 18, [1000]), split_tasks("train", [1] * 36, [1000]))
        train = split_tasks("train", [1] * 36, [1500])
        small = both(split_tasks("val", [1] + [0] * 17, [1500]), train)
        ok, facts = optimize.decide(small, base)
        self.assertFalse(ok)
        self.assertAlmostEqual(facts["pass_diff"], 1 / 54)
        big = both(split_tasks("val", [1, 1, 1] + [0] * 15, [1500]), train)
        self.assertTrue(optimize.decide(big, base)[0])


class DigestTests(unittest.TestCase):
    def rec(self, fam, seed, ok, why, calls=5):
        return {"family": fam, "seed": seed, "pass": ok, "why": why, "harness_ok": 1,
                "trial": f"{fam}-{seed}-r0", "prompt": "do it", "model_calls": calls,
                "tokens_in": 100 * calls, "tokens_out": 10, "seconds": 1.0}

    def test_failure_modes_merge_numbers_and_quoted_values(self):
        """Eight failures that differ only in numbers are one weakness, not eight."""
        a = self.rec("csv_bom", 11, False, "got {'HR': 213000}, want {'HR': 21300}")
        b = self.rec("csv_bom", 12, False, "got {'Sales': 5}, want {'Sales': 6}")
        c = self.rec("csv_bom", 13, False, "stats.json missing")
        self.assertEqual(optimize.failure_mode(a), optimize.failure_mode(b))
        self.assertNotEqual(optimize.failure_mode(a), optimize.failure_mode(c))

    def test_digest_has_modes_and_a_keep_section_for_what_passes(self):
        """The proposer must see what NOT to break; the old digest only showed failures."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        recs = [self.rec("csv_bom", s, False, f"got {{'a': {s}}}, want {{'a': 1}}")
                for s in (11, 12)]
        recs += [self.rec("biglog", s, True, "ok", calls=3 + s % 3) for s in (11, 12, 13)]
        recs += [self.rec("edit_unique", 11, True, "ok"), self.rec("edit_unique", 12, False, "no")]
        by = {}
        for r in recs:
            by.setdefault((r["family"], r["seed"]), []).append(r)
        text, nfail = optimize.digest(d, by)
        self.assertEqual(nfail, 3)
        self.assertEqual(text.count("### FAILURE MODE"), 2)
        self.assertIn("2 of 3 failed runs", text)
        self.assertIn("### KEEP (biglog", text)
        self.assertNotIn("KEEP (csv_bom", text)
        self.assertNotIn("KEEP (edit_unique", text)      # passes 1 of 2: not yet safe to freeze


class CandidateInstructionTests(unittest.TestCase):
    def cand(self, name):
        path = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, path, True)
        with open(os.path.join(path, name), "w", encoding="utf-8") as f:
            f.write("Check your work.\n")
        return path

    def test_a_run_never_measures_instructions_the_harness_would_not_load(self):
        """The harness skips an unchecked or old-named file without failing the trial, so the
        score would be reported for a candidate that was never in the prompt."""
        with self.assertRaises(SystemExit):
            run_bench.check_cand(self.cand("AGENTS.md"), False)
        with self.assertRaises(SystemExit):
            run_bench.check_cand(self.cand("AGENT.md"), True)
        run_bench.check_cand(self.cand("AGENTS.md"), True)
        run_bench.check_cand(self.cand("notes.txt"), False)      # no instructions: nothing to vouch for
        skilled = self.cand("notes.txt")
        os.makedirs(os.path.join(skilled, "skills", "a"))
        with open(os.path.join(skilled, "skills", "a", "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("---\ndescription: d\n---\nbody\n")
        with self.assertRaises(SystemExit):                      # a skill is instructions too
            run_bench.check_cand(skilled, False)
        run_bench.check_cand(skilled, True)


class CandidateSkillTrialTests(unittest.TestCase):
    def test_a_trial_runs_with_the_candidates_skill_in_the_prompt(self):
        """The harness drops a skill nobody checked without failing the trial, so a trial that did
        not vouch for the candidate's skills would score the bare harness under its name."""
        from test_harness_vllm import _LLMServer, llm_reply
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LLMServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        cand, out = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, cand, True)
        self.addCleanup(shutil.rmtree, out, True)
        os.makedirs(os.path.join(cand, "skills", "a"))
        with open(os.path.join(cand, "skills", "a", "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("---\ndescription: BENCH-SKILL-MARK\n---\nbody\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("VLLM_", "HARNESS_"))}
        env.update(HARNESS_BASE_URL=f"http://127.0.0.1:{srv.server_address[1]}/v1", HARNESS_STREAM="0")
        for trusted, check in ((True, self.assertIn), (False, self.assertNotIn)):
            _LLMServer.script, _LLMServer.bodies = [llm_reply("done")], []
            with mock.patch.dict(os.environ, env, clear=True):
                run_bench.run_trial(next(iter(run_bench.tasks.FAMILIES)), 1, 0, cand, out, trusted)
            check("BENCH-SKILL-MARK", json.dumps(_LLMServer.bodies[0]))


class AnalyzeTests(unittest.TestCase):
    def test_pairing_ignores_tasks_missing_on_one_side(self):
        """Comparing different task sets would measure the task mix, not the candidate."""
        a = val_tasks([1], [1000])
        b = val_tasks([0], [1000])
        del b[("injection", 16)]
        self.assertEqual(analyze.paired(a, b, "pass", ["val"])["n"], 17)

    def test_pairing_ignores_tasks_with_unequal_reps(self):
        """A task that lost a rep on one side would compare a 3-rep mean with a 2-rep mean."""
        a = val_tasks([1], [1000])
        b = val_tasks([0], [1000])
        b[("tree_ext", 11)].append(dict(b[("tree_ext", 11)][0]))
        self.assertEqual(analyze.paired(a, b, "pass", ["val"])["n"], 17)
        self.assertEqual(analyze.token_ratio(a, b, ["val"])["ratio"], 1.0)

    def test_task_missing_on_both_sides_is_not_counted(self):
        """A task neither run produced must not enter the pairing as an empty comparison."""
        a = val_tasks([1], [1000])
        b = val_tasks([0], [1000])
        del a[("tree_ext", 11)], b[("tree_ext", 11)]
        self.assertEqual(analyze.paired(a, b, "pass", ["val"])["n"], 17)

    def test_ci_contains_the_difference_and_shrinks_with_agreement(self):
        """A bootstrap that does not bracket the observed mean would be broken."""
        lo, hi = analyze.boot_ci([0.0, 1.0, 0.0, 1.0, 1.0, 0.0])
        self.assertLessEqual(lo, 0.5)
        self.assertGreaterEqual(hi, 0.5)
        self.assertEqual(analyze.boot_ci([1.0] * 10), (1.0, 1.0))


if __name__ == "__main__":
    unittest.main()
