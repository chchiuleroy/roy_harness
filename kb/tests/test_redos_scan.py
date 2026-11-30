"""tools/redos_scan.py: the regex extractors, the verdict rules and the exit codes. A scanner that has never been seen to flag a slow pattern
(and to stay quiet on a fast one) proves nothing, so the end-to-end test runs a known quadratic pattern and a linear one through real child processes."""
import os
import re
import shutil
import sys
import unittest
from unittest import mock

from .support import SRC, tmpdir

ROOT = os.path.dirname(SRC)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import redos_scan  # noqa: E402


class JsExtraction(unittest.TestCase):
    def pats(self, code):
        return [(p, f) for _, p, f in redos_scan.js_regexes(code)]

    def test_literals_with_flags_and_after_call_paren(self):
        code = 's.replace(/\\s+/g, " "); var ok = /^ab+c$/i.test(s);'
        self.assertEqual(self.pats(code), [("\\s+", "g"), ("^ab+c$", "i")])

    def test_division_is_not_a_regex(self):
        # after an identifier, a number or a closing paren a slash divides; reading it as a regex would invent patterns
        self.assertEqual(self.pats("var r = (a + b) / 2 / c; var q = x / y / z;"), [])

    def test_regex_after_return_and_operators(self):
        self.assertEqual(self.pats("function f(s) { return /x+/.test(s) && !/y/.test(s); }"), [("x+", ""), ("y", "")])

    def test_slash_inside_a_character_class_does_not_end_the_literal(self):
        self.assertEqual(self.pats("var a = /[/]+z/;"), [("[/]+z", "")])

    def test_strings_comments_and_templates_hide_slashes(self):
        code = 'var u = "a/b/c"; // /x/\n/* /y/ */ var t = `/z/ ${1}`; var r = /w/;'
        self.assertEqual(self.pats(code), [("w", "")])

    def test_line_numbers_follow_the_block_offset(self):
        found = redos_scan.js_regexes("var a = 1;\nvar r = /q/;\n", base_line=10)
        self.assertEqual(found, [(11, "q", "")])

    def test_script_blocks_are_cut_out_of_html(self):
        html = "<style>a/b/c{}</style>\n<script>var r = /k+/;</script>\n<script>var s = /m/g;</script>"
        blocks = redos_scan.scripts_from_text(html)
        self.assertEqual([(line, [(p, f) for _, p, f in redos_scan.js_regexes(code)]) for line, code in blocks],
                         [(2, [("k+", "")]), (3, [("m", "g")])])


class PyExtraction(unittest.TestCase):
    def test_constants_flags_and_dynamic_patterns(self):
        d = tmpdir(self)
        path = os.path.join(d, "m.py")
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write("import re\nA = re.compile(r'a+', re.I | re.M)\nB = re.search(some_name, text)\nC = other.search('zz', text)\nD = re.sub(r'\\s+', ' ', t)\n")
        found = redos_scan.py_regexes(path)
        self.assertEqual(found[0], ("py", 2, "a+", int(re.I | re.M)))
        self.assertEqual(found[1][0], "py-dynamic")   # not scanned, but reported
        self.assertEqual(found[2], ("py", 5, "\\s+", 0))
        self.assertEqual(len(found), 3)               # other.search is not the re module

    def test_unparsable_file_is_reported_not_skipped(self):
        d = tmpdir(self)
        path = os.path.join(d, "bad.py")
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write("def (:\n")
        self.assertEqual(redos_scan.py_regexes(path)[0][0], "ERR")


class Verdict(unittest.TestCase):
    SIZES = (100, 1000)

    def row(self, small, large, name="sp*N+x"):
        return {(name, 100): small, (name, 1000): large}

    def test_fast_and_linear_is_not_flagged(self):
        self.assertFalse(redos_scan.judge(self.row(0.001, 0.01), self.SIZES)[0])

    def test_growth_much_faster_than_the_input_is_flagged_even_under_the_limit(self):
        flagged, _, why = redos_scan.judge(self.row(0.02, 1.5), self.SIZES)
        self.assertTrue(flagged)
        self.assertIn("sp*N+x", why[0])

    def test_slow_in_absolute_terms_is_flagged(self):
        self.assertTrue(redos_scan.judge(self.row(1.0, 3.0), self.SIZES)[0])

    def test_timeout_and_error_are_flagged(self):
        self.assertTrue(redos_scan.judge(self.row(0.001, "TIMEOUT"), self.SIZES)[0])
        self.assertTrue(redos_scan.judge(self.row(0.001, "ERROR: bad pattern"), self.SIZES)[0])

    def test_small_noise_is_not_growth(self):
        # 0.000 -> 0.4 s is more than 20x but under the 0.5 s floor: timer noise, not a quadratic pattern
        self.assertFalse(redos_scan.judge(self.row(0.0, 0.4), self.SIZES)[0])


@unittest.skipUnless(shutil.which("node"), "node is needed for the JavaScript half")
class EndToEnd(unittest.TestCase):
    def test_quadratic_patterns_are_flagged_and_linear_ones_are_not(self):
        items = [
            {"id": 0, "lang": "py", "pat": r"\s*$", "flags": 0},
            {"id": 1, "lang": "py", "pat": r"[a-z]+", "flags": 0},
            {"id": 2, "lang": "js", "pat": r"\s*$", "flags": ""},
            {"id": 3, "lang": "js", "pat": r"[a-z]+", "flags": "g"},
        ]
        # The limit covers the whole child process, start-up included. 3 s was too tight: on a busy machine (a CI runner running the whole
        # suite; reproduced locally with 3 busy loops per CPU, 1 run in 3) a linear pattern timed out while the child was still starting
        # and was flagged. 10 s leaves room; the quadratic ones still exceed it (Python about 60 s at 60,000 characters, JS above 2 s).
        sizes = (4000, 60000)
        table = redos_scan.scan(items, tmpdir(self), sizes, timeout=10)
        judged = {i: redos_scan.judge(table[i], sizes) for i in range(4)}
        verdict = {i: flagged for i, (flagged, _, _) in judged.items()}
        self.assertEqual(verdict, {0: True, 1: False, 2: True, 3: False}, {i: why for i, (_, _, why) in judged.items()})


class ExitCodes(unittest.TestCase):
    def run_main(self, real, slow_ids):
        def fake_scan(items, workdir, sizes, timeout, workers=8):
            return {it["id"]: {("x", s): (5.0 if it["id"] in slow_ids else 0.001) for s in sizes} for it in items}
        with mock.patch.object(redos_scan, "collect", return_value=real), mock.patch.object(redos_scan, "scan", side_effect=fake_scan), \
                mock.patch("builtins.print"):
            return redos_scan.main(["--sizes", "10,100"])

    REAL = [{"lang": "py", "file": "f.py", "line": 1, "pat": "a", "flags": 0}]

    def test_clean_scan_exits_0(self):
        self.assertEqual(self.run_main(self.REAL, slow_ids={1, 2}), 0)   # ids 1 and 2 are the two controls

    def test_a_slow_real_pattern_exits_1(self):
        self.assertEqual(self.run_main(self.REAL, slow_ids={0, 1, 2}), 1)

    def test_a_control_that_is_not_flagged_exits_2_even_when_everything_else_is_clean(self):
        self.assertEqual(self.run_main(self.REAL, slow_ids=set()), 2)

    def test_one_blind_control_is_enough(self):
        self.assertEqual(self.run_main(self.REAL, slow_ids={1}), 2)


if __name__ == "__main__":
    unittest.main()
