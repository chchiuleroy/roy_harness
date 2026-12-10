"""Tests for the recovery from a request that does not fit the model's context.

Compaction runs on the token count of the LAST successful request, so one round that adds a lot of tool
output can go from "under the threshold" to "refused" in a single step, and every later request is the same
refused request: the session is stuck. The design under test: only vLLM's "prompt plus output is too long"
answer counts; the conversation is made smaller in a copy (cut the last batch of tool results, then compact if
that helps), written back only if it really got smaller, and sent once more.

Run:  python -X utf8 -m unittest discover -s tests -v
Each test's docstring says WHY the behaviour matters, not just what it is.
"""
import contextlib
import http.server
import io
import json
import os
import sys
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import isolated_home  # noqa: E402,F401  (before the harness: never the real home folder)
SRC = os.path.join(HERE, "..", "src", "harness")
sys.path.insert(0, SRC)
import harness_vllm as hv  # noqa: E402
import test_harness_vllm as tv  # noqa: E402  (Base, llm_reply, tool_call)
from test_harness_vision import png  # noqa: E402


def too_long(prompt=262137, out=8):
    """What the configured vLLM server answered on 2026-12-04, stream and non-stream alike. The recorded
    text was cut after "(para"; the tail here is filled in and nothing depends on it."""
    return (400, {"error": {"message":
            f"This model's maximum context length is 262144 tokens. However, you requested {out} output "
            f"tokens and your prompt contains at least {prompt} input tokens, for a total of at least "
            f"{prompt + out} tokens. Please reduce the length of the input prompt or the number of "
            f"requested output tokens. (parameter=input_tokens, value={prompt})",
            "type": "BadRequestError", "param": "input_tokens", "code": 400}})


BAD_MAX_TOKENS = (400, {"error": {"message":
    "max_tokens=262244cannot be greater than max_model_len=max_total_tokens=262144. Please request fewer "
    "output tokens. (parameter=max_tokens, value=262244)", "type": "BadRequestError",
    "param": "max_tokens", "code": 400}})
OTHER_400 = (400, {"error": {"message": "tool_choice is not supported", "code": 400}})


def ok(text="fine"):
    return (200, tv.llm_reply(text))


class _Server(http.server.BaseHTTPRequestHandler):
    """answer(body) -> (status, payload) decides; every request body is kept."""
    answer = None
    bodies = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
        type(self).bodies.append(body)
        status, payload = type(self).answer(body)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def script(*replies):
    left = list(replies)
    return lambda body: left.pop(0)


class Wire(tv.Base):
    def setUp(self):
        super().setUp()
        _Server.bodies = []
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Server)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self._saved = (hv.BASE_URL, hv.BACKOFF, hv.PROVIDER, hv.SESSION_FILE, hv.STREAM,
                       hv.MAX_ROUNDS, hv.PICTURES_REFUSED[0])
        hv.BASE_URL = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"
        hv.BACKOFF, hv.PROVIDER, hv.SESSION_FILE, hv.STREAM = 0.01, "vllm", None, False
        hv.PICTURES_REFUSED[0] = False
        hv.STATS.reset()

    def tearDown(self):
        (hv.BASE_URL, hv.BACKOFF, hv.PROVIDER, hv.SESSION_FILE, hv.STREAM,
         hv.MAX_ROUNDS, hv.PICTURES_REFUSED[0]) = self._saved
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def answer(self, fn):
        _Server.answer = staticmethod(fn)


class TestWhatCountsAsTooLong(Wire):
    """Only the one answer that a smaller conversation can cure may start a recovery: acting on any other
    400 would cut the user's history and still fail."""

    def ask(self, **kw):
        return hv.call_llm([{"role": "user", "content": "hi"}], None, "sys", **kw)

    def refused(self, ask):
        """-> the error, whatever kind: the tests below are about WHICH kind it is."""
        with self.assertRaises(hv.LLMError) as got:
            ask()
        return got.exception

    def test_the_servers_total_overflow_is_recognised_stream_and_not(self):
        for on_text in (None, lambda t: None):
            self.answer(script(too_long()))
            error = self.refused(lambda: self.ask(on_text=on_text))
            self.assertIsInstance(error, hv.ContextOverflow)
            self.assertIn("HTTP 400", str(error))

    def test_the_whole_body_is_read_before_judging_it(self):
        """The real answer is longer than the 300 bytes that are shown to the user."""
        self.assertGreater(len(json.dumps(too_long()[1])), 300)
        self.answer(script(too_long(prompt=253953, out=8192)))
        self.assertIsInstance(self.refused(self.ask), hv.ContextOverflow)

    def test_other_400s_stay_ordinary_errors(self):
        quoted = (400, {"error": {"message": "bad prompt: " + too_long()[1]["error"]["message"]}})
        top_level = (400, {"object": "error", "message": too_long()[1]["error"]["message"]})
        for reply in (BAD_MAX_TOKENS, OTHER_400, quoted, top_level, (400, b"not json"),
                      (400, {"error": "x"}), (400, [1]), (400, {"error": {"message": None}}),
                      (400, b"[" * 100_000)):
            self.answer(script(reply))
            with self.assertRaises(hv.LLMError) as got:
                self.ask()
            self.assertNotIsInstance(got.exception, hv.ContextOverflow, str(reply)[:80])

    def test_a_provider_that_was_never_measured_is_left_alone(self):
        hv.PROVIDER = "llamacpp"
        self.answer(script(too_long()))
        with self.assertRaises(hv.LLMError) as got:
            self.ask()
        self.assertNotIsInstance(got.exception, hv.ContextOverflow)

    def picture_history(self):
        with open("a.png", "wb") as f:
            f.write(png())
        ref, why = hv.make_image_ref("a.png")
        self.assertFalse(why)
        return [{"role": "user", "content": [{"type": "text", "text": "look"}, ref]}]

    def test_too_long_with_and_without_pictures_keeps_pictures_on(self):
        """The pictures are innocent: switching them off would blind the model for the rest of the run."""
        msgs = self.picture_history()
        self.answer(script(too_long(), too_long()))
        self.assertIsInstance(self.refused(lambda: hv.call_llm(msgs, None, "sys")), hv.ContextOverflow)
        self.assertFalse(hv.PICTURES_REFUSED[0])
        self.assertEqual(len(_Server.bodies), 2)

    def test_the_answer_without_pictures_is_the_one_that_counts(self):
        msgs = self.picture_history()
        self.answer(script(too_long(), OTHER_400))
        with self.assertRaises(hv.LLMError) as got:
            hv.call_llm(msgs, None, "sys")
        self.assertNotIsInstance(got.exception, hv.ContextOverflow)
        self.assertFalse(hv.PICTURES_REFUSED[0])


def batch(sizes, fill="x"):
    """An assistant message asking for len(sizes) calls, then their results."""
    calls = [tv.tool_call(f"c{i}", command=f"type f{i}") for i in range(len(sizes))]
    return [{"role": "assistant", "content": "", "tool_calls": calls}] + [
        {"role": "tool", "tool_call_id": f"c{i}", "content": (f"<{i}>" + fill * n)[:n]}
        for i, n in enumerate(sizes)]


def sized(limit, summary="SUMMARY", reply="done"):
    """A server with a small context: a conversation over `limit` characters is refused."""
    def fn(body):
        if "tools" not in body:                                    # the summariser's request
            return ok(summary) if summary is not None else OTHER_400
        return too_long() if len(json.dumps(body["messages"])) > limit else ok(reply)
    return fn


class TestRecovery(Wire):
    def turn(self, msgs, depth=0, label=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            text = hv.run_loop(msgs, hv.tools_for(depth), "sys", quiet=True, depth=depth, label=label)
        return text, out.getvalue()

    def main_requests(self):
        return [b for b in _Server.bodies if "tools" in b]

    def saved(self):
        with open("session.json", "rb") as f:
            return json.loads(f.read().decode("utf-8"))

    def history(self, sizes):
        return [{"role": "user", "content": "read them all"}] + batch(sizes)

    def test_a_refused_turn_is_cut_saved_and_sent_once_more(self):
        """What is on disk must be what the model was shown, or a resumed session is stuck again."""
        hv.SESSION_FILE = "session.json"
        msgs = self.history([30_000] * 4)
        server, disk = sized(80_000), []
        def watch(body):
            if os.path.exists("session.json"):
                disk.append(self.saved())                    # as it stood when this request arrived
            return server(body)
        self.answer(watch)
        text, out = self.turn(msgs)
        self.assertEqual(text, "done")
        self.assertEqual(len(self.main_requests()), 2)
        self.assertIn("too long", out)
        sent = self.main_requests()[-1]["messages"][1:]
        self.assertTrue(disk == [sent], "not on disk before it was sent again")
        on_disk = self.saved()
        self.assertEqual(on_disk[:-1], sent)
        self.assertEqual(on_disk, msgs)
        self.assertEqual(hv.repair_interrupted(on_disk), 0)

    def test_twenty_big_results_get_smaller_and_every_call_keeps_one_result(self):
        """Compaction alone did not help here (measured 606,004 -> 606,629 characters): the batch is kept
        whole. Each call must still have exactly its own result or the server rejects the array."""
        msgs = self.history([30_000] * 20)
        self.answer(sized(100_000))
        self.turn(msgs)
        results = [m for m in msgs if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], [f"c{i}" for i in range(20)])
        self.assertLessEqual(sum(len(m["content"]) for m in results), hv.RECOVERY_RESULT_CHARS)
        for i, m in enumerate(results):
            self.assertTrue(m["content"].startswith(f"<{i}>"), m["content"][:20])
            self.assertIn("characters cut", m["content"])
        self.assertEqual([c["id"] for c in msgs[1]["tool_calls"]], [f"c{i}" for i in range(20)])

    def test_the_total_holds_even_when_a_share_is_shorter_than_the_notice(self):
        """Hundreds of calls leave each one less room than the usual notice: the notice must not be what
        keeps the batch over its budget."""
        msgs = self.history([300] * 800)
        cut = [m["content"] for m in hv.cut_last_results(msgs) if m["role"] == "tool"]
        self.assertEqual(len(cut), 800)
        self.assertLessEqual(sum(map(len, cut)), hv.RECOVERY_RESULT_CHARS)
        self.assertTrue(all(c.endswith("[cut]") for c in cut), cut[0])

    def test_small_results_keep_all_their_text_and_leave_the_rest_to_big_ones(self):
        msgs = self.history([100, 40_000, 200, 70_000])
        before = [m["content"] for m in msgs]
        self.answer(sized(80_000))
        self.turn(msgs)
        self.assertEqual(msgs[2]["content"], before[2])
        self.assertEqual(msgs[4]["content"], before[4])
        big = len(msgs[3]["content"]), len(msgs[5]["content"])
        self.assertEqual(sum(big) + 300, hv.RECOVERY_RESULT_CHARS)
        self.assertLessEqual(abs(big[0] - big[1]), 1)

    def test_messages_after_the_batch_are_kept_and_the_older_batch_is_not_the_one_cut(self):
        msgs = (self.history([500]) + batch([30_000] * 4)
                + [{"role": "user", "content": "<system-reminder>\ntask done\n</system-reminder>"}])
        old, note = dict(msgs[2]), dict(msgs[-1])
        self.answer(sized(80_000, summary=None))
        self.turn(msgs)
        self.assertEqual(msgs[2], old)
        self.assertEqual(msgs[-2], note)

    def test_an_answer_that_cutting_cannot_cure_changes_nothing(self):
        hv.SESSION_FILE = "session.json"
        for reply in (BAD_MAX_TOKENS, OTHER_400, (400, b"who knows")):
            msgs = self.history([30_000] * 4)
            hv.checkpoint(msgs)
            before = json.dumps(msgs)
            _Server.bodies = []
            self.answer(script(reply))
            with self.assertRaises(hv.LLMError):
                self.turn(msgs)
            self.assertEqual(json.dumps(msgs), before)
            self.assertEqual(json.dumps(self.saved()), before)
            self.assertEqual(len(_Server.bodies), 1)

    def test_nothing_to_shrink_raises_the_overflow_and_says_what_was_tried(self):
        hv.SESSION_FILE = "session.json"
        msgs = [{"role": "user", "content": "x" * 90_000}]
        hv.checkpoint(msgs)
        before = json.dumps(msgs)
        self.answer(sized(80_000))
        with self.assertRaises(hv.ContextOverflow) as got:
            self.turn(msgs)
        self.assertIn("maximum context length", str(got.exception))
        self.assertIn("unchanged", str(got.exception))
        self.assertEqual(json.dumps(msgs), before)
        self.assertEqual(json.dumps(self.saved()), before)
        self.assertEqual(len(self.main_requests()), 1)

    def test_it_recovers_only_once_for_one_request(self):
        """A server that keeps refusing must not be asked forever."""
        msgs = self.history([30_000] * 4)
        self.answer(sized(100))
        with self.assertRaises(hv.ContextOverflow) as got:
            self.turn(msgs)
        self.assertIn("still too long", str(got.exception))
        self.assertEqual(len(self.main_requests()), 2)

    def old_talk(self):
        msgs = [{"role": "user", "content": "plan: the code is KESTREL-81"}]
        for i in range(6):
            msgs.append({"role": "assistant", "content": "y" * 20_000})
            msgs.append({"role": "user", "content": f"go on {i}"})
        return msgs + batch([50])

    def test_compaction_is_used_when_cutting_the_results_is_not_enough(self):
        msgs = self.old_talk()
        self.answer(sized(90_000))
        text, _ = self.turn(msgs)
        self.assertEqual(text, "done")
        self.assertIn(hv.SUMMARY_MARK, msgs[0]["content"])
        self.assertIn("KESTREL-81", msgs[0]["content"])
        self.assertEqual(hv.STATS.summary()["compactions"], 1)

    def test_a_summary_bigger_than_what_it_replaces_is_thrown_away(self):
        hv.SESSION_FILE = "session.json"
        msgs = self.history([30_000] * 4)
        msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}] + msgs
        msgs += [{"role": "user", "content": f"u{i}"} for i in range(hv.KEEP_RECENT - 5)]
        self.answer(sized(100_000, summary="long " * 4_000))
        self.turn(msgs)
        self.assertEqual(msgs[0], {"role": "user", "content": "a"})
        self.assertEqual(hv.STATS.summary()["compactions"], 0)

    def test_a_failing_summariser_leaves_no_half_change_and_keeps_the_first_error(self):
        msgs = self.old_talk()
        before = json.dumps(msgs)
        self.answer(sized(90_000, summary=None))
        with self.assertRaises(hv.ContextOverflow) as got:
            self.turn(msgs)
        self.assertIn("maximum context length", str(got.exception))
        self.assertEqual(json.dumps(msgs), before)

    def test_a_subagent_recovers_in_its_own_array_and_writes_no_session(self):
        hv.SESSION_FILE = "session.json"
        main = [{"role": "user", "content": "delegate"}]
        hv.checkpoint(main)
        hv._LAST_IN[id(main)] = 123
        sub = self.history([30_000] * 4)
        self.answer(sized(80_000))
        text, _ = self.turn(sub, depth=1, label="s1")
        self.assertEqual(text, "done")
        self.assertEqual(self.saved(), main)
        self.assertEqual(hv._LAST_IN[id(main)], 123)

    def test_a_later_round_of_the_same_turn_can_recover_again(self):
        """"Once" is per refused request: the next batch of results can overflow too."""
        with open("big.txt", "w", encoding="utf-8") as f:
            f.write("z" * 20_000)
        read = (200, tv.tool_call_reply("read_file", {"path": "big.txt"}))
        self.answer(script(too_long(), read, too_long(), ok("read it")))
        msgs = self.history([30_000] * 4)
        with mock.patch.object(hv, "RECOVERY_RESULT_CHARS", 2_000):
            text, _ = self.turn(msgs)
        self.assertEqual(text, "read it")
        self.assertEqual(len(self.main_requests()), 4)
        self.assertLessEqual(len(msgs[-2]["content"]), 2_000)

    def test_the_recovery_does_not_use_up_a_round(self):
        hv.MAX_ROUNDS = 1
        msgs = self.history([30_000] * 4)
        self.answer(sized(80_000))
        text, out = self.turn(msgs)
        self.assertEqual(text, "done")
        self.assertNotIn("MAX_ROUNDS", out)


if __name__ == "__main__":
    unittest.main()
