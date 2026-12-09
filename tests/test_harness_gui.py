"""Tests for src/harness/harness_gui.py and the harness' --jsonl mode.

The GUI can make the harness run commands, so half of these are about who is allowed to ask
(token, Host, Origin, content type). The other half run real harness processes against a
scripted fake model: events come out as JSON lines, an approval is answered by its id and by
nothing else, and a stopped session resumes from its file.

Run:  python -X utf8 -m unittest discover -s tests -v
Each test's docstring says WHY the behaviour matters, not just what it is.
"""
import http.client
import http.server
import json
import base64
import hashlib
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import isolated_home  # noqa: E402,F401  (before the harness: never the real home folder)
SRC = os.path.join(HERE, "..", "src", "harness")
sys.path.insert(0, SRC)
import harness_gui as gui  # noqa: E402

TOKEN = "test-token-123"


class FakeLLM(http.server.BaseHTTPRequestHandler):
    """Scripted OpenAI-style server: each request pops the next reply (JSON, or ("sse", text))."""
    script, bodies = [], []

    def log_message(self, *a):
        pass

    def do_POST(self):
        type(self).bodies.append(json.loads(self.rfile.read(int(self.headers.get("content-length", 0)))))
        item = type(self).script.pop(0)
        if isinstance(item, tuple):                          # streaming reply
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            text = item[1]
            evs = [{"choices": [{"index": 0, "delta": {"content": text[:3]}}]},
                   {"choices": [{"index": 0, "delta": {"content": text[3:]}}]},
                   {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                   {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}}]
            for ev in evs:
                self.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            return
        body = json.dumps(item).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(body)


def text_reply(text):
    return {"choices": [{"message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}


def command_reply(command):
    return {"choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "run_command", "arguments": json.dumps({"command": command})}}]}}],
        "usage": {}}


class GuiBase(unittest.TestCase):
    stream = "0"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project = os.path.join(self._tmp.name, "project")
        os.mkdir(self.project)
        self.home = os.path.join(self._tmp.name, "home")
        self._patches = [
            mock.patch.object(gui, "HOME", self.home),
            mock.patch.object(gui, "SESSIONS", os.path.join(self.home, "sessions")),
            mock.patch.object(gui, "REGISTRY", gui.Registry()),
        ]
        for p in self._patches:
            p.start()
        FakeLLM.script, FakeLLM.bodies = [], []
        self.llm = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
        threading.Thread(target=self.llm.serve_forever, daemon=True).start()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("VLLM_", "HARNESS_"))}
        env.update(HARNESS_BASE_URL=f"http://127.0.0.1:{self.llm.server_address[1]}/v1",
                   HARNESS_STREAM=self.stream, HARNESS_MODEL="fake", PYTHONUTF8="1")
        self._env = mock.patch.dict(os.environ, env, clear=True)
        self._env.start()
        self.srv = gui.make_server(0, TOKEN, self.project)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        gui.REGISTRY.stop_all()
        self.srv.shutdown()
        self.srv.server_close()
        self.llm.shutdown()
        self._env.stop()
        for p in self._patches:
            p.stop()
        for _ in range(20):                                  # a child may still hold the folder
            try:
                self._tmp.cleanup()
                break
            except OSError:
                time.sleep(0.2)

    def call(self, method, path, body=None, headers=None, raw=None):
        h = {"Host": f"127.0.0.1:{self.port}", "Authorization": f"Bearer {TOKEN}",
             "Content-Type": "application/json"}
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request(method, path, body=raw if raw is not None else
                  (json.dumps(body) if body is not None else None), headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data

    def new_session(self, mode="normal"):
        st, s = self.call("POST", "/api/sessions", {"cwd": self.project, "mode": mode})
        self.assertEqual(st, 200, s)
        return s["id"], gui.REGISTRY.get(s["id"])

    def wait(self, session, pred, what, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            with session.cond:
                for ev in session.events:
                    if pred(ev):
                        return ev
            time.sleep(0.05)
        self.fail(f"no event: {what}; saw {[e.get('kind') for e in session.events]} "
                  f"{[e.get('text') for e in session.events if e.get('kind') in ('stderr', 'log')]}")

    def kinds(self, session):
        return [e["kind"] for e in session.events]


class TestWhoMayAsk(GuiBase):
    """The server can start commands on this machine: every way in has to be shut."""

    def test_no_token_no_api(self):
        """A page in another tab of your browser can reach localhost; without the token it gets nothing."""
        for headers in ({"Authorization": None}, {"Authorization": "Bearer wrong"},
                        {"Authorization": "Basic " + TOKEN}):
            st, _ = self.call("GET", "/api/sessions", headers=headers)
            self.assertEqual(st, 401, headers)

    def test_a_foreign_host_name_is_refused(self):
        """DNS rebinding: evil.example resolving to 127.0.0.1 would carry its own Host header."""
        st, _ = self.call("GET", "/api/sessions", headers={"Host": "evil.example"})
        self.assertEqual(st, 403)
        st, _ = self.call("GET", "/", headers={"Host": "evil.example"})
        self.assertEqual(st, 403)

    def test_a_foreign_origin_is_refused(self):
        """A cross-site POST carries Origin; even with a leaked token it must not be accepted."""
        st, _ = self.call("POST", "/api/sessions", {"cwd": self.project},
                          headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        st, _ = self.call("GET", "/api/sessions", headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 200)

    def test_posts_must_be_json(self):
        """A form post (text/plain) skips the browser's preflight; requiring JSON restores it."""
        st, _ = self.call("POST", "/api/sessions", raw="{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 415)

    def test_bad_bodies_and_folders(self):
        st, _ = self.call("POST", "/api/sessions", raw="not json")
        self.assertEqual(st, 400)
        st, _ = self.call("POST", "/api/sessions", {"cwd": os.path.join(self.project, "nope")})
        self.assertEqual(st, 400)
        st, _ = self.call("POST", "/api/sessions", {"cwd": self.project, "mode": "yolo"})
        self.assertEqual(st, 400)
        st, _ = self.call("POST", "/api/sessions/../../x/send", {"text": "x"})
        self.assertEqual(st, 404)

    def test_a_session_needs_a_named_folder(self):
        """An empty field used to mean 'the server's own folder' (realpath of '' is the current
        directory), so a session could start inside the repo by accident."""
        for body in ({}, {"cwd": ""}, {"cwd": "   "}):
            st, _ = self.call("POST", "/api/sessions", body)
            self.assertEqual(st, 400, body)
        self.assertEqual(gui.REGISTRY.listing(), [])

    def test_the_markdown_script_has_the_same_host_check_as_the_page(self):
        """The page loads its markdown parser as a script of its own (so Node can test it)."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/md.js", headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        body = r.read().decode("utf-8")
        self.assertEqual(r.status, 200)
        self.assertIn("javascript", r.getheader("Content-Type"))
        self.assertIn("parseMarkdown", body)
        c.close()
        st, _ = self.call("GET", "/md.js", headers={"Host": "evil.example"})
        self.assertEqual(st, 403)

    def test_the_page_loads_the_script_with_its_nonce(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/", headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        page = r.read().decode("utf-8")
        nonce = r.getheader("Content-Security-Policy").split("'nonce-")[1].split("'")[0]
        self.assertIn(f'<script nonce="{nonce}" src="/md.js"></script>', page)

    def test_the_page_carries_a_nonce_csp_and_no_token(self):
        """The page is the one place model text meets the DOM: a CSP with a nonce backs up
        textContent, and the token must never be in what the server sends."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/", headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        page = r.read().decode("utf-8")
        csp = r.getheader("Content-Security-Policy")
        self.assertEqual(r.status, 200)
        nonce = csp.split("'nonce-")[1].split("'")[0]
        self.assertIn(f'nonce="{nonce}"', page)
        self.assertNotIn("__NONCE__", page)
        self.assertNotIn(TOKEN, page)
        self.assertNotIn("unsafe-inline", csp)
        self.assertFalse("innerHTML" in page or "insertAdjacentHTML" in page   # the rule the page lives by
                         or "outerHTML" in page or "document.write" in page)


class TestMessagesToEvents(unittest.TestCase):
    def test_a_session_file_becomes_the_events_a_live_run_makes(self):
        """Resume shows the old conversation with the same renderer as a live one."""
        msgs = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": "ok", "tool_calls": [
                    {"id": "c1", "function": {"name": "read_file", "arguments": '{"path":"a"}'}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "data"}]
        ev = gui.messages_to_events(msgs)
        self.assertEqual([e["kind"] for e in ev], ["user", "assistant", "tool_call", "tool_result"])
        self.assertEqual(ev[2]["id"], ev[3]["id"])
        self.assertTrue(all(e["history"] for e in ev))

    def test_what_the_harness_wrote_into_a_user_message_is_not_shown_as_the_persons_words(self):
        """Three things live in user-role messages without being typed: the summary that
        replaces a compacted conversation, reminders glued in front of a typed line, and the note
        of a wake-up with no typed line. Replaying them as speech bubbles put the harness'
        words (a wall of 'USER MESSAGES (verbatim...)') in the person's mouth."""
        summary = ("<system-reminder>\nEarlier conversation was compacted. Summary of everything "
                   "before this point:\nTASK: x\n\nUSER MESSAGES (verbatim, kept by the harness, "
                   "as JSON): {}\n</system-reminder>")
        glued = "<system-reminder>\nBackground task b1 finished.\n</system-reminder>\nwhat happened?"
        wake = ("<system-reminder>\nScheduled wakeup a1 fired.\n</system-reminder>\n"
                "(No new user message: the harness woke you because of the events above.)")
        only = "<system-reminder>\nsomething happened\n</system-reminder>"
        ev = gui.messages_to_events([{"role": "user", "content": c} for c in (summary, glued, wake, only)])
        self.assertEqual([e["kind"] for e in ev], ["summary", "user", "notice", "notice"])
        self.assertIn("TASK: x", ev[0]["text"])
        self.assertEqual(ev[1]["text"], "what happened?")                 # only what was typed
        self.assertNotIn("system-reminder", " ".join(e["text"] for e in ev if e["kind"] == "user"))

    def test_a_message_with_a_picture_replays_as_words_then_picture(self):
        """The person's own message that carries a picture is shown as what they typed plus a
        line for the picture; the harness' view_image message (reminder text only) stays a line."""
        ref = {"type": "image_ref", "name": "shot.png", "path": "C:/x/shot.png", "width": 8, "height": 6}
        ev = gui.messages_to_events([{"role": "user", "content": [{"type": "text", "text": "what is this?"}, ref]}])
        self.assertEqual([(e["kind"], e.get("text") or e.get("name")) for e in ev],
                         [("user", "what is this?"), ("image", "shot.png")])
        note = "<system-reminder>\nThe harness attached shot.png because view_image was called\n</system-reminder>"
        ev = gui.messages_to_events([{"role": "user", "content": [{"type": "text", "text": note}, ref]}])
        self.assertEqual([e["kind"] for e in ev], ["image"])

    def test_a_person_typing_the_summary_sentence_is_still_a_person(self):
        """Only the harness' own head ('<system-reminder>' + that sentence) is a summary. Someone
        who writes the sentence in ordinary text is shown as what they are (found by the review)."""
        typed = "Earlier conversation was compacted. -- is the sentence I want to ask about"
        ev = gui.messages_to_events([{"role": "user", "content": typed}])
        self.assertEqual([(e["kind"], e["text"]) for e in ev], [("user", typed)])

    def test_a_picture_the_harness_attached_is_not_shown_as_something_the_person_typed(self):
        """view_image puts a user-role message in the session; replaying it as a speech bubble
        would put the harness' words in the person's mouth."""
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>attached</system-reminder>"},
            {"type": "image_ref", "name": "a.png", "path": "C:/x/a.png", "width": 8, "height": 6}]}]
        ev = gui.messages_to_events(msgs)
        self.assertEqual([(e["kind"], e["name"], e["width"]) for e in ev], [("image", "a.png", 8)])


class TestSessionBuffer(unittest.TestCase):
    def test_trimming_the_oldest_events_keeps_sequence_numbers_stable(self):
        """A page that asks from an old seq must get the oldest event still held, not a gap or a
        repeat; seq is the page's cursor, so it can never be renumbered."""
        s = gui.Session("0" * 12, ".")
        with mock.patch.object(gui, "MAX_EVENTS", 10):
            for i in range(25):
                s.add({"kind": "log", "text": str(i)})
        seqs = [e["seq"] for e in s.events]
        self.assertEqual(seqs, list(range(s.base, s.base + len(s.events))))
        self.assertEqual(seqs[-1], 24)
        self.assertGreater(s.base, 0)
        self.assertLessEqual(len(s.events), 10)
        self.assertEqual(s.events[-1]["text"], "24")


class _Gone:
    """A harness process that has already exited and whose pipes are drained."""
    stdin = stdout = stderr = None

    def __init__(self, lines=()):
        self.stdout = _Pipe(lines)
        self.stdin = _Pipe(())
        self.pid = 0

    def wait(self):
        return 1

    def poll(self):
        return 1


class _Pipe:
    def __init__(self, lines):
        self._lines = list(lines)

    def __iter__(self):
        return iter(self._lines)

    def close(self):
        pass


class TestStaleProcessEvents(unittest.TestCase):
    def test_an_old_process_cannot_end_or_speak_for_the_new_one(self):
        """stop() then start() can swap the process before the old reader thread has finished.
        Its late `exited` would show the running new harness as dead and wipe its open
        approval question (found by the second review)."""
        s = gui.Session("1" * 12, ".")
        old, new = _Gone([b'{"kind":"log","text":"late line from the old one"}\n']), _Gone()
        s.proc = new                                      # start() already replaced it
        s.add({"kind": "ask", "rid": "q1", "what": "x"})  # the new process asked something
        s._pump_out(old)                                  # ... and only now the old reader finishes
        kinds = [e["kind"] for e in s.events]
        self.assertNotIn("exited", kinds)
        self.assertNotIn("log", kinds)
        self.assertIn("q1", s.pending)                    # the open question survived
        s._pump_out(new)                                  # the current process ending still counts
        self.assertEqual(s.events[-1]["kind"], "exited")
        self.assertEqual(s.pending, {})

    def test_exited_says_whether_the_person_stopped_it_or_it_ended_by_itself(self):
        """A forced kill ends with a non-zero exit code, the same as a crash. The page used to show
        "harness exited (code 1)" for both, so a person who pressed Stop read it as a failure. Only the
        process stop() killed may be marked stopped; one that died on its own must still show its code.
        Mutation: drop `stopped_proc = proc` from stop() and the first assertion fails; mark every
        exit as stopped and the second fails."""
        s = gui.Session("3" * 12, ".")
        crashed, killed = _Gone(), _Gone()
        s.proc = crashed
        s._pump_out(crashed)
        self.assertEqual(s.events[-1]["code"], 1)
        self.assertIs(s.events[-1]["stopped"], False)
        s.proc = killed
        s.stopped_proc = killed                           # what stop() records just before it kills the tree
        s._pump_out(killed)
        self.assertIs(s.events[-1]["stopped"], True)
        s.proc = crashed                                  # a later process that dies by itself is not "stopped" because an earlier one was
        s._pump_out(crashed)
        self.assertIs(s.events[-1]["stopped"], False)

    def test_stop_marks_the_process_only_when_a_person_asked(self):
        """Server shutdown ends the sessions too (stop_all). Nobody pressed Stop there, so the exit
        must not read as "stopped by you". Mutation: make stop() ignore by_user and the second case fails."""
        s = gui.Session("4" * 12, ".")

        class Alive(_Gone):
            def poll(self):
                return None
        for by_user in (True, False):
            p = Alive()
            s.proc, s.stopped_proc = p, None
            with mock.patch.object(gui.harness_hooks, "kill_tree") as kill:
                s.stop(by_user=by_user)
            kill.assert_called_once_with(p)                  # the process is ended either way
            self.assertIs(s.stopped_proc is p, by_user)

    def test_the_swap_cannot_happen_between_the_check_and_the_add(self):
        """The same guard, but the window the third review found: start() swaps the process
        while the old reader is between 'am I current?' and 'add the event'. The swap is held
        open here; the old reader must wait for it and then see that it is no longer current.
        Mutation: take the lock out of _add_if_current and this test fails."""
        s = gui.Session("2" * 12, ".")
        old, new = _Gone(), _Gone()
        s.proc = old
        sent = []
        with s.gen_lock:                                  # start() is in the middle of swapping
            t = threading.Thread(target=lambda: sent.append(
                s._add_if_current(old, {"kind": "exited", "code": 1})))
            t.start()
            time.sleep(0.3)                               # the old reader is at (or past) its check
            s.proc = new
        t.join(10)
        self.assertEqual(sent, [False])
        self.assertEqual(s.events, [])


class TestTerminalModeIsUnchanged(unittest.TestCase):
    """Without --jsonl, emit() must print what print() printed. Run in a real process: emit is
    the one place every terminal line now goes through."""

    def run_py(self, code):
        import subprocess
        out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True,
                             text=True, encoding="utf-8", cwd=SRC, timeout=60,
                             env={**os.environ, "HARNESS_BASE_URL": "http://127.0.0.1:1/v1",
                                  "HARNESS_MODEL": "x"})
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_emit_prints_the_terminal_text_and_nothing_for_results(self):
        out = self.run_py(
            "import harness_vllm as hv\n"
            "hv.emit('tool_call', term='  [tool] f({})', id='c1', name='f', args='{}')\n"
            "hv.emit('tool_result', id='c1', text='SECRET-RESULT', chars=13)\n"
            "hv.emit('assistant_delta', term='ab', end='', flush=True, text='ab')\n"
            "hv.emit('assistant_end', term='')\n"
            "hv.emit('state', mode='normal')\n")
        self.assertEqual(out, "  [tool] f({})\nab\n")

    def test_clear_says_nothing_in_a_terminal(self):
        """The `cleared` event is for the GUI only: a terminal user sees exactly what they saw before."""
        out = self.run_py("import harness_vllm as hv\n"
                          "print(hv.slash('/clear', [{'role': 'user', 'content': 'x'}]))\n")
        self.assertEqual(out, "(True, [])\n")

    def test_jsonl_mode_turns_stray_prints_into_log_events(self):
        """One raw line on stdout would break the JSON stream the page reads."""
        out = self.run_py(
            "import sys, harness_vllm as hv\n"
            "hv.enter_jsonl()\n"
            "print('plain line')\n"
            "sys.stdout.write('part'); sys.stdout.write('ial\\n\\n')\n"
            "hv.emit('state', mode='safe')\n")
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual([(e["kind"], e.get("text")) for e in lines],
                         [("log", "plain line"), ("log", "partial"), ("state", None)])


def png_bytes(w=8, h=6, color=(220, 30, 30), noise=0):
    """A real PNG (stdlib only); `noise` bytes of random data per row make a big one."""
    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))
    raw = b"".join(b"\x00" + (os.urandom(w * 3) if noise else bytes(color) * w) for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 0 if noise else 6)) + chunk(b"IEND", b""))


class TestAttachments(GuiBase):
    """Paste / drop / pick a picture: it is uploaded to the session, then sent by id with a message."""

    def upload(self, sid, name, data, **kw):
        return self.call("POST", f"/api/sessions/{sid}/upload",
                         {"name": name, "data": base64.b64encode(data).decode()}, **kw)

    def test_a_picture_is_kept_under_its_hash_outside_the_project(self):
        """Nothing the model can write to (the project folder) may hold the person's picture."""
        sid, s = self.new_session()
        data = png_bytes()
        st, r = self.upload(sid, "my shot.png", data)
        self.assertEqual(st, 200, r)
        self.assertEqual(r["id"], hashlib.sha256(data).hexdigest() + ".png")
        self.assertEqual((r["name"], r["bytes"]), ("my shot.png", len(data)))
        stored = os.path.join(gui.SESSIONS, sid + ".images", r["id"])
        with open(stored, "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertNotEqual(os.path.commonpath([os.path.realpath(stored), os.path.realpath(self.project)]),
                            os.path.realpath(self.project))

    def test_a_picture_bigger_than_a_normal_request_still_goes_through(self):
        """A normal body is capped at 1 MB; a picture as base64 is a third bigger than the file."""
        sid, s = self.new_session()
        data = png_bytes(500, 500, noise=1)                          # about 750 KB of file, 1 MB as base64
        self.assertGreater(len(base64.b64encode(data)), gui.MAX_BODY)
        st, r = self.upload(sid, "big.png", data)
        self.assertEqual(st, 200, r)

    def test_what_is_not_a_picture_is_refused(self):
        sid, s = self.new_session()
        for name, data in (("notes.png", b"just some words"), ("empty.png", b""),
                           ("huge.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 5_000_100)):
            st, _ = self.upload(sid, name, data)
            self.assertEqual(st, 400, name)
        st, _ = self.call("POST", f"/api/sessions/{sid}/upload", {"name": "x.png", "data": "!!! not base64 !!!"})
        self.assertEqual(st, 400)
        self.assertFalse(os.path.exists(os.path.join(gui.SESSIONS, sid + ".images")))   # nothing was kept

    def test_upload_has_the_same_guards_as_everything_else(self):
        sid, s = self.new_session()
        data = png_bytes()
        self.assertEqual(self.upload(sid, "a.png", data, headers={"Authorization": None})[0], 401)
        self.assertEqual(self.upload(sid, "a.png", data, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.upload("0" * 12, "a.png", data)[0], 404)
        st, _ = self.call("POST", f"/api/sessions/{sid}/upload", raw="{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 415)

    def test_send_takes_uploaded_ids_and_nothing_else(self):
        """The page names a picture by the id the server gave it; it cannot name a path."""
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        st, r = self.upload(sid, "a.png", png_bytes())
        good = r["id"]
        # "names.json" really exists in the pictures folder: only the id check can refuse it
        for bad in (["../../etc/passwd"], ["C:/Windows/win.ini"], ["0" * 64 + ".png"], [good] * 5, "not a list",
                    [123], [good, "..\\x.png"], ["names.json"], [good + "/../names.json"]):
            st, _ = self.call("POST", f"/api/sessions/{sid}/send", {"text": "look", "images": bad})
            self.assertEqual(st, 400, bad)
        self.assertEqual([e for e in s.events if e["kind"] == "user"], [])        # none of them was delivered
        st, _ = self.call("POST", f"/api/sessions/{sid}/send", {"text": "", "images": []})
        self.assertEqual(st, 400)                                                  # still nothing to say
        st, _ = self.call("POST", f"/api/sessions/{sid}/send", {"text": "/stats", "images": [good]})
        self.assertEqual(st, 400)                                                  # a command takes no picture

    def test_the_model_gets_the_picture_the_person_attached(self):
        """The whole way: upload, send with words, the request to the model holds the bytes, the
        session keeps only a reference under the person's own file name."""
        FakeLLM.script = [text_reply("a red rectangle")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        data = png_bytes(8, 6)
        st, r = self.upload(sid, "my shot.png", data)
        st, _ = self.call("POST", f"/api/sessions/{sid}/send", {"text": "what is this?", "images": [r["id"]]})
        self.assertEqual(st, 200)
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        sent = [m for m in FakeLLM.bodies[0]["messages"] if m["role"] == "user"][-1]["content"]
        self.assertEqual([p["type"] for p in sent], ["text", "image_url"])
        self.assertEqual(sent[1]["image_url"]["url"], "data:image/png;base64," + base64.b64encode(data).decode())
        echo = next(e for e in s.events if e["kind"] == "user")
        self.assertEqual((echo["text"], echo["images"]), ("what is this?", ["my shot.png"]))
        self.assertEqual([e["name"] for e in s.events if e["kind"] == "image"], ["my shot.png"])
        with open(s.file, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved[0]["content"][1]["name"], "my shot.png")
        self.assertNotIn("base64", json.dumps(saved))
        self.assertEqual(s.title, "what is this?")

    def test_a_picture_alone_is_a_message(self):
        FakeLLM.script = [text_reply("I see a rectangle")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        st, r = self.upload(sid, "only.png", png_bytes())
        st, _ = self.call("POST", f"/api/sessions/{sid}/send", {"text": "", "images": [r["id"]]})
        self.assertEqual(st, 200)
        self.wait(s, lambda e: e.get("text") == "I see a rectangle", "answer")
        self.assertTrue(s.title)                                                    # something to find it by in the list

    def test_the_csp_lets_the_page_show_blob_pictures_and_nothing_wider(self):
        """Thumbnails are made from blob: URLs of files the page itself holds; everything else stays shut."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/", headers={"Host": f"127.0.0.1:{self.port}"})
        csp = c.getresponse().getheader("Content-Security-Policy")
        self.assertIn("img-src blob:", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("img-src blob: data:", csp)
        self.assertNotIn("*", csp)


class TestRealHarness(GuiBase):
    def test_a_turn_comes_out_as_events(self):
        """--jsonl: ready, the user line, the answer, usage, state and turn_end, in that order."""
        FakeLLM.script = [text_reply("hello back")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        st, _ = self.call("POST", f"/api/sessions/{sid}/send", {"text": "hi there"})
        self.assertEqual(st, 200)
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        k = self.kinds(s)
        for a, b in (("ready", "user"), ("user", "turn_start"), ("turn_start", "usage"),
                     ("turn_start", "assistant"), ("assistant", "turn_end"),
                     ("usage", "turn_end")):
            self.assertLess(k.index(a), k.index(b), k)
        self.assertEqual(k[-2:], ["turn_end", "state"])           # the panel is refreshed after a turn
        a = next(e for e in s.events if e["kind"] == "assistant")
        self.assertEqual(a["text"], "hello back")
        u = next(e for e in s.events if e["kind"] == "usage")
        self.assertEqual((u["tokens_in"], u["tokens_out"]), (5, 1))
        state = [e for e in s.events if e["kind"] == "state"][-1]
        self.assertEqual(state["mode"], "normal")
        self.assertTrue(os.path.exists(s.file))               # the session file is outside the project
        self.assertFalse(os.path.exists(os.path.join(self.project, "session.json")))

    def test_non_ascii_survives_the_pipes(self):
        """cp950 in the middle would turn Chinese into question marks; the wire is ASCII JSON."""
        FakeLLM.script = [text_reply("收到：測試")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "你好，世界"})
        a = self.wait(s, lambda e: e["kind"] == "assistant", "assistant")
        self.assertEqual(a["text"], "收到：測試")
        with open(s.file, encoding="utf-8") as f:
            self.assertEqual(json.load(f)[0]["content"], "你好，世界")

    def test_every_line_the_harness_prints_is_valid_json(self):
        """Startup notes, slash output and any stray print() must become log events, or one
        raw line would corrupt the stream the page reads."""
        FakeLLM.script = []
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "/help"})
        log = self.wait(s, lambda e: e["kind"] == "log" and "/compact" in e.get("text", ""), "help log")
        self.assertEqual([e for e in s.events if e["kind"] == "stderr"], [])
        self.assertIn("/mode", log["text"])

    def test_streamed_text_arrives_in_pieces_then_an_end(self):
        """The page appends deltas to one bubble and closes it on assistant_end."""
        with mock.patch.dict(os.environ, {"HARNESS_STREAM": "1"}):
            FakeLLM.script = [("sse", "streamed answer")]
            sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "go"})
        self.wait(s, lambda e: e["kind"] == "assistant_end", "assistant_end")
        deltas = [e["text"] for e in s.events if e["kind"] == "assistant_delta"]
        self.assertGreaterEqual(len(deltas), 2)
        self.assertEqual("".join(deltas), "streamed answer")

    def test_a_tool_call_and_its_result_share_an_id(self):
        FakeLLM.script = [command_reply("echo tool-ran"), text_reply("done")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "run it"})
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        call = next(e for e in s.events if e["kind"] == "tool_call")
        res = next(e for e in s.events if e["kind"] == "tool_result")
        self.assertEqual((call["id"], call["name"]), (res["id"], "run_command"))
        self.assertIn("tool-ran", res["text"])
        self.assertIn("echo tool-ran", call["args"])             # the full command, not a clipped line

    def test_an_approval_is_answered_by_its_id_and_nothing_else(self):
        """The core safety property of the GUI: a typed message, a stale id or a wrong id
        must never count as 'yes'. Mutation check: if any line answered, the first assertion fails."""
        FakeLLM.script = [command_reply("echo approved-run"), text_reply("finished"),
                          text_reply("the queued y")]
        sid, s = self.new_session(mode="safe")
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "do it"})
        ask = self.wait(s, lambda e: e["kind"] == "ask", "ask")
        self.assertIn("echo approved-run", ask["what"])
        self.assertTrue(ask["rid"])
        # a user message while the question is open: queued, NOT taken as the answer
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "y"})
        time.sleep(1.0)
        self.assertNotIn("tool_result", self.kinds(s))
        st, _ = self.call("POST", f"/api/sessions/{sid}/answer", {"rid": "q999", "text": "y"})
        self.assertEqual(st, 409)
        self.assertNotIn("tool_result", self.kinds(s))
        st, _ = self.call("POST", f"/api/sessions/{sid}/answer", {"rid": ask["rid"], "text": "y"})
        self.assertEqual(st, 200)
        res = self.wait(s, lambda e: e["kind"] == "tool_result", "tool_result")
        self.assertIn("approved-run", res["text"])
        st, _ = self.call("POST", f"/api/sessions/{sid}/answer", {"rid": ask["rid"], "text": "y"})
        self.assertEqual(st, 409)                                # an id works once
        # the typed "y" was not lost: it ran as an ordinary message after the approval
        self.wait(s, lambda e: e.get("text") == "the queued y", "queued message answered")

    def test_the_harness_itself_drops_an_answer_to_another_question(self):
        """The server checks the id too, but the harness is the last line: it must not rely on
        its caller. Talk to the process directly, past the server's check."""
        FakeLLM.script = [command_reply("echo direct-run"), text_reply("finished")]
        sid, s = self.new_session(mode="safe")
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "do it"})
        ask = self.wait(s, lambda e: e["kind"] == "ask", "ask")
        self.assertTrue(s.send({"type": "answer", "rid": "q999", "text": "y"}))   # not the open question
        time.sleep(1.0)
        self.assertNotIn("tool_result", self.kinds(s))
        self.assertTrue(s.send({"type": "answer", "rid": ask["rid"], "text": "y"}))
        res = self.wait(s, lambda e: e["kind"] == "tool_result", "tool_result")
        self.assertIn("direct-run", res["text"])

    def test_declining_denies_the_call(self):
        FakeLLM.script = [command_reply("echo should-not-run"), text_reply("ok")]
        sid, s = self.new_session(mode="safe")
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "do it"})
        ask = self.wait(s, lambda e: e["kind"] == "ask", "ask")
        self.call("POST", f"/api/sessions/{sid}/answer", {"rid": ask["rid"], "text": "n"})
        res = self.wait(s, lambda e: e["kind"] == "tool_result", "tool_result")
        self.assertTrue(res["text"].startswith("DENIED"), res["text"])
        self.assertNotIn("should-not-run", res["text"])

    def test_stop_then_resume_continues_the_same_conversation(self):
        """Stop is a hard kill (the harness' crash recovery is what makes that safe); resume
        must give the model the earlier turn back and the page the history."""
        FakeLLM.script = [text_reply("first answer"), text_reply("second answer")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "remember KESTREL-81"})
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        self.call("POST", f"/api/sessions/{sid}/stop", {})
        exited = self.wait(s, lambda e: e["kind"] == "exited", "exited")
        self.assertTrue(exited["stopped"], exited)               # a forced kill ends with a non-zero code: the page must not read as a crash
        self.assertFalse(s.running)
        st, _ = self.call("POST", f"/api/sessions/{sid}/send", {"text": "x"})
        self.assertEqual(st, 409)                                # nobody home: say so
        # a fresh server process knows the session only from the files
        fresh = gui.Registry().get(sid)
        self.assertEqual([e["kind"] for e in fresh.events], ["user", "assistant"])
        self.assertTrue(fresh.events[0]["history"])
        self.assertIn("remember KESTREL-81", fresh.events[0]["text"])
        n = len(s.events)
        st, _ = self.call("POST", f"/api/sessions/{sid}/resume", {})
        self.assertEqual(st, 200)
        self.wait(s, lambda e: e["kind"] == "ready" and e["seq"] >= n, "ready again")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "what was the code?"})
        self.wait(s, lambda e: e.get("text") == "second answer", "second answer")
        with open(s.file, encoding="utf-8") as f:
            roles = [m["role"] for m in json.load(f)]
        self.assertEqual(roles, ["user", "assistant", "user", "assistant"])

    def test_simultaneous_resumes_start_one_harness(self):
        """Two tabs (or a double click) can send resume at once; a second process on the same
        session file that nobody tracks could not be stopped from the GUI and writes the same file."""
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        s.stop()
        self.wait(s, lambda e: e["kind"] == "exited", "exited")
        n = len(s.events)
        gate = threading.Barrier(6)

        def go():
            gate.wait()
            s.start()
        threads = [threading.Thread(target=go) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.wait(s, lambda e: e["kind"] == "ready" and e["seq"] >= n, "ready again")
        time.sleep(4)                                            # a second harness would say ready too
        readies = [e for e in s.events if e["kind"] == "ready" and e["seq"] >= n]
        self.assertEqual(len(readies), 1, self.kinds(s))

    def test_two_sessions_do_not_share_anything(self):
        """One process per session: the global state of the harness cannot leak across tabs."""
        FakeLLM.script = [text_reply("for a"), text_reply("for b")]
        a, sa = self.new_session()
        b, sb = self.new_session(mode="auto")
        self.wait(sa, lambda e: e["kind"] == "ready", "ready a")
        self.wait(sb, lambda e: e["kind"] == "ready", "ready b")
        self.assertNotEqual(sa.proc.pid, sb.proc.pid)
        ra = next(e for e in sa.events if e["kind"] == "ready")
        rb = next(e for e in sb.events if e["kind"] == "ready")
        self.assertEqual((ra["mode"], rb["mode"]), ("normal", "auto"))
        self.assertNotEqual(sa.file, sb.file)
        st, listing = self.call("GET", "/api/sessions")
        self.assertEqual({x["id"] for x in listing["sessions"]}, {a, b})

    def test_clear_is_announced_and_slash_lines_are_marked(self):
        """/clear makes the model forget; the page used to show nothing at all, so the old chat
        looked as if it still counted. The echo of a slash line is marked so the page can show
        it as a command, not as something the person said."""
        FakeLLM.script = [text_reply("first answer")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "hello"})
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "/clear"})
        self.wait(s, lambda e: e["kind"] == "cleared", "cleared")
        users = {e["text"]: e for e in s.events if e["kind"] == "user"}
        self.assertNotIn("slash", users["hello"])
        self.assertTrue(users["/clear"]["slash"])
        time.sleep(0.5)
        with open(s.file, encoding="utf-8") as f:
            self.assertEqual(json.load(f), [])                      # what the model remembers: nothing

    def test_the_session_summary_counts_its_events(self):
        """The page uses the count to tell replayed history (no 'unread' marker) from live events."""
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        st, listing = self.call("GET", "/api/sessions")
        row = next(x for x in listing["sessions"] if x["id"] == sid)
        self.assertGreaterEqual(row["events"], 2)
        self.assertEqual(row["events"], s.base + len(s.events))

    def test_the_stream_replays_from_a_sequence_number(self):
        """A reloaded page asks for from=N and gets exactly the rest, as one JSON per line."""
        FakeLLM.script = [text_reply("x")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "go"})
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", f"/api/sessions/{sid}/stream?from=2",
                  headers={"Host": f"127.0.0.1:{self.port}", "Authorization": f"Bearer {TOKEN}"})
        r = c.getresponse()
        got = []
        while len(got) < len(s.events) - 2:
            line = r.fp.readline().strip()
            if line:
                got.append(json.loads(line))
        c.close()
        self.assertEqual([e["seq"] for e in got], list(range(2, len(s.events))))

    def open_stream(self, sid, start=0, timeout=10):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        c.request("GET", f"/api/sessions/{sid}/stream?from={start}",
                  headers={"Host": f"127.0.0.1:{self.port}", "Authorization": f"Bearer {TOKEN}"})
        return c, c.getresponse()

    def test_the_stream_of_a_stopped_session_ends_after_the_last_event(self):
        """A browser allows six connections to one host. A stream that never ends for a session that
        is not running used up one each: with six tabs open, no request (send, answer, stop) got
        through any more and the page looked frozen."""
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/stop", {})
        self.wait(s, lambda e: e["kind"] == "exited", "exited")
        c, r = self.open_stream(sid)
        kinds = [json.loads(line)["kind"] for line in r.read().decode("utf-8").splitlines() if line.strip()]
        c.close()
        self.assertEqual(kinds[-1], "exited")                        # all of it arrived, then the end
        self.assertIn("ready", kinds)

    def test_the_stream_of_a_session_loaded_from_disk_ends_too(self):
        """After a server restart every session is 'not running'; none of them may hold a connection."""
        FakeLLM.script = [text_reply("hello again")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "hi"})
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        gui.REGISTRY.stop_all()
        gui.REGISTRY = gui.Registry()                                # a restarted server: nothing in memory
        c, r = self.open_stream(sid)
        body = r.read().decode("utf-8")                              # returns: the stream ended
        c.close()
        kinds = [json.loads(line)["kind"] for line in body.splitlines() if line.strip()]
        self.assertIn("user", kinds)                                 # the saved history came first
        self.assertNotIn("ready", kinds)                             # it is history only: no harness runs

    def test_the_stream_waits_for_exited_when_the_process_is_gone_but_the_event_is_not_in_yet(self):
        """The reader thread adds `exited` after the process is already dead. A stream that ended in
        that gap would hand the page 'not running' without the event that tells it why."""
        s = gui.Session("2" * 12, self.project)
        s.proc = _Gone()                                             # poll() says it exited
        s.add({"kind": "ready"})
        with gui.REGISTRY.lock:
            gui.REGISTRY.live[s.id] = s
        c, r = self.open_stream(s.id, start=0, timeout=2)
        self.assertIn(b"ready", r.fp.readline())
        late = threading.Timer(0.7, lambda: s.add({"kind": "exited", "code": 1}))
        late.start()
        got = r.fp.readline()                                        # blocks until the event arrives
        late.join()
        c.close()
        self.assertIn(b"exited", got)

    def test_the_stream_of_a_running_session_stays_open(self):
        """The counterpart: while the harness runs, the page keeps receiving what it says."""
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        c, r = self.open_stream(sid, start=s.base + len(s.events), timeout=1.5)
        with self.assertRaises(OSError):                             # nothing to read, and no end of file
            r.fp.readline()
        c.close()

    def test_the_stream_of_a_resumed_session_carries_on_from_where_the_page_was(self):
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/stop", {})
        self.wait(s, lambda e: e["kind"] == "exited", "exited")
        seen = s.base + len(s.events)
        st, _ = self.call("POST", f"/api/sessions/{sid}/resume", {})
        self.assertEqual(st, 200)
        c, r = self.open_stream(sid, start=seen)
        first = None
        while first is None:
            line = r.fp.readline().strip()
            if line:
                first = json.loads(line)
        c.close()
        self.assertGreaterEqual(first["seq"], seen)                  # new events only, from the resumed harness


class TestSessionActions(GuiBase):
    """Copy, keep as a file, delete: what a person does with a whole session."""

    def idle_session(self, messages, title="my talk"):
        """A session as the harness would have left it (no process): a conversation file, a title, a folder."""
        s = gui.REGISTRY.create(self.project, "normal")
        s.title = title
        s.save_meta()
        os.makedirs(gui.SESSIONS, exist_ok=True)
        with open(s.file, "w", encoding="utf-8") as f:
            json.dump(messages, f)
        return s

    def export(self, sid, fmt, headers=None):
        h = {"Host": f"127.0.0.1:{self.port}", "Authorization": f"Bearer {TOKEN}"}
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("GET", f"/api/sessions/{sid}/export?format={fmt}", headers=h)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, r, body

    def test_a_copy_has_the_conversation_and_its_own_pictures(self):
        """A copy is for trying another direction from the same point. If it shared the original's
        picture files, deleting the original would silently break the copy."""
        s = self.idle_session([])
        pic = s.keep_picture("shot.png", png_bytes())
        ref = {"type": "image_ref", "path": os.path.join(s.images_dir, pic["id"]), "name": "shot.png",
               "sha256": pic["id"].split(".")[0], "width": 8, "height": 6}
        messages = [{"role": "user", "content": [{"type": "text", "text": "look at this"}, ref]},
                    {"role": "assistant", "content": "I see red"}]
        with open(s.file, "w", encoding="utf-8") as f:
            json.dump(messages, f)
        st, c = self.call("POST", f"/api/sessions/{s.id}/copy", {})
        self.assertEqual(st, 200, c)
        self.assertNotEqual(c["id"], s.id)
        self.assertEqual((c["title"], c["cwd"], c["mode"], c["running"]), ("my talk (副本)", s.cwd, "normal", False))
        copy = gui.REGISTRY.get(c["id"])
        self.assertEqual([e["kind"] for e in copy.events], ["user", "image", "assistant"])
        with open(copy.file, encoding="utf-8") as f:
            copied = json.load(f)
        new_path = copied[0]["content"][1]["path"]
        self.assertEqual(os.path.dirname(os.path.abspath(new_path)), os.path.abspath(copy.images_dir))
        self.assertTrue(os.path.isfile(new_path))
        self.assertEqual(copied[1], messages[1])
        self.assertEqual(gui.Registry().get(c["id"]).title, "my talk (副本)")   # a fresh server finds it on disk
        st, _ = self.call("POST", f"/api/sessions/{s.id}/delete", {})
        self.assertEqual(st, 200)
        self.assertTrue(os.path.isfile(new_path), "deleting the original took the copy's picture with it")

    def test_a_copy_of_a_running_session_is_not_started_and_the_original_is_untouched(self):
        """Copying must not run anything: the person decides when the copy goes (resume)."""
        FakeLLM.script = [text_reply("first answer")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "remember KESTREL-81"})
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        st, c = self.call("POST", f"/api/sessions/{sid}/copy", {})
        self.assertEqual(st, 200, c)
        copy = gui.REGISTRY.get(c["id"])
        self.assertIsNone(copy.proc)
        self.assertTrue(s.running)
        with open(s.file, encoding="utf-8") as f1, open(copy.file, encoding="utf-8") as f2:
            self.assertEqual(json.load(f1), json.load(f2))

    def test_a_copy_resumes_when_the_gui_s_files_are_inside_the_project(self):
        """With the home folder as the project the GUI's session files are inside it, where the
        harness resumes only what it wrote. A copy is written by the GUI, which vouches for
        exactly those bytes: changed afterwards, it is refused like any other file."""
        s = gui.REGISTRY.create(self._tmp.name, "safe")
        self.assertTrue(os.path.abspath(s.file).startswith(os.path.abspath(self._tmp.name)))
        with open(s.file, "w", encoding="utf-8") as f:
            json.dump([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}], f)
        ids = [self.call("POST", f"/api/sessions/{s.id}/copy", {})[1]["id"] for _ in range(2)]
        kept, changed = [gui.REGISTRY.get(i) for i in ids]
        with open(changed.file, "ab") as f:
            f.write(b" ")
        self.call("POST", f"/api/sessions/{kept.id}/resume", {})
        self.wait(kept, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{changed.id}/resume", {})
        self.wait(changed, lambda e: e["kind"] == "stderr" and "did not write it" in e.get("text", ""),
                  "the refusal")

    def test_a_session_nobody_has_spoken_in_can_be_copied(self):
        """No conversation file yet is a normal state (a session just created), not an error."""
        s = gui.REGISTRY.create(self.project, "safe")
        st, c = self.call("POST", f"/api/sessions/{s.id}/copy", {})
        self.assertEqual(st, 200, c)
        self.assertEqual((c["mode"], c["title"], c["events"]), ("safe", "", 0))

    def test_save_gives_the_whole_conversation_as_json(self):
        """The .json is the harness' own file: it is what a later import or a diff would use,
        so nothing may be cut or reformatted away from it."""
        messages = [{"role": "user", "content": "hi " + "x" * 6000}, {"role": "assistant", "content": "收到"}]
        s = self.idle_session(messages)
        st, r, body = self.export(s.id, "json")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), messages)
        self.assertIn("attachment", r.getheader("Content-Disposition"))
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")

    def test_save_as_markdown_cannot_be_broken_by_what_a_tool_printed(self):
        """A tool result can contain ``` (any file with a code block). If the export fenced it with
        three backticks the rest of the file would turn into 'code' or the other way round."""
        printed = "before\n```\ninside\n```\nafter"
        messages = [{"role": "user", "content": "show the file"},
                    {"role": "assistant", "content": "ok", "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\": \"a.md\"}"}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": printed},
                    {"role": "assistant", "content": "done"}]
        s = self.idle_session(messages)
        st, r, body = self.export(s.id, "md")
        self.assertEqual(st, 200)
        text = body.decode("utf-8")
        self.assertTrue(text.startswith("# my talk"))
        for part in ("## 你", "show the file", "## 助理", "read_file", "done"):
            self.assertIn(part, text)
        lines = text.splitlines()
        i = lines.index("````text")                                  # one backtick more than the longest run inside
        self.assertEqual(lines[i + 1:i + 6], printed.splitlines())
        self.assertEqual(lines[i + 6], "````")

    def test_save_refuses_what_it_cannot_make_and_has_the_usual_guards(self):
        s = self.idle_session([])
        self.assertEqual(self.export(s.id, "pdf")[0], 400)
        self.assertEqual(self.export("0" * 12, "md")[0], 404)
        self.assertEqual(self.export(s.id, "md", headers={"Authorization": None})[0], 401)
        self.assertEqual(self.export(s.id, "md", headers={"Origin": "http://evil.example"})[0], 403)
        with open(s.file, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(self.export(s.id, "json")[0], 400)           # an unreadable file is said, not turned into []

    def test_delete_stops_the_harness_and_removes_what_the_gui_keeps(self):
        """Deleting a running session must not leave a harness running with its files gone, and
        must not touch the project folder (the person's work is there)."""
        marker = os.path.join(self.project, "keep-me.txt")
        with open(marker, "w") as f:
            f.write("mine")
        FakeLLM.script = [text_reply("answer")]
        sid, s = self.new_session()
        self.wait(s, lambda e: e["kind"] == "ready", "ready")
        self.call("POST", f"/api/sessions/{sid}/send", {"text": "hello"})
        self.wait(s, lambda e: e["kind"] == "turn_end", "turn_end")
        self.assertEqual(self.upload_picture(sid)[0], 200)
        proc = s.proc
        self.assertTrue(os.path.isfile(s.file) and os.path.isdir(s.images_dir))
        st, _ = self.call("POST", f"/api/sessions/{sid}/delete", {})
        self.assertEqual(st, 200)
        self.assertIsNotNone(proc.poll(), "the harness is still running")
        for path in (s.file, s.file + ".tmp", s.meta_file, s.images_dir):
            self.assertFalse(os.path.exists(path), path)
        self.assertTrue(os.path.isfile(marker))
        self.assertNotIn(sid, [x["id"] for x in self.call("GET", "/api/sessions")[1]["sessions"]])
        self.assertIsNone(gui.Registry().get(sid))                   # a restarted server does not find it either
        for method, path in (("POST", f"/api/sessions/{sid}/send"), ("POST", f"/api/sessions/{sid}/resume"),
                             ("POST", f"/api/sessions/{sid}/delete"), ("POST", f"/api/sessions/{sid}/copy"),
                             ("GET", f"/api/sessions/{sid}/stream")):
            self.assertEqual(self.call(method, path, {} if method == "POST" else None)[0], 404, path)
        self.assertEqual(self.export(sid, "md")[0], 404)

    def upload_picture(self, sid):
        return self.call("POST", f"/api/sessions/{sid}/upload",
                         {"name": "a.png", "data": base64.b64encode(png_bytes()).decode()})

    def test_a_deleted_session_cannot_be_written_back_by_a_late_call(self):
        """A resume, a title update or an upload that was already on its way when the delete
        happened would otherwise recreate files for a session that is gone."""
        s = self.idle_session([])
        old = gui.REGISTRY.get(s.id)
        st, _ = self.call("POST", f"/api/sessions/{s.id}/delete", {})
        self.assertEqual(st, 200)
        old.title = "late title"
        old.save_meta()
        old.start()
        with self.assertRaises(ValueError):
            old.keep_picture("a.png", png_bytes())
        self.assertIsNone(old.proc)
        self.assertEqual(os.listdir(gui.SESSIONS), [])

    def test_copy_and_delete_have_the_same_guards_as_everything_else(self):
        s = self.idle_session([])
        for act in ("copy", "delete"):
            path = f"/api/sessions/{s.id}/{act}"
            self.assertEqual(self.call("POST", path, {}, headers={"Authorization": None})[0], 401)
            self.assertEqual(self.call("POST", path, {}, headers={"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(self.call("POST", path, raw="{}", headers={"Content-Type": "text/plain"})[0], 415)
        self.assertTrue(os.path.isfile(s.meta_file))                # none of the refused calls did anything
        self.assertEqual(len(os.listdir(gui.SESSIONS)), 2)         # the conversation and its title, no stray copy

    def test_a_delete_that_fails_leaves_a_session_that_is_still_listed_and_can_be_deleted_again(self):
        """On Windows a file can be locked for a moment. The page must not lose a session whose files
        are still on disk (it would come back after a restart, or stay forever with no way to remove it)."""
        s = self.idle_session([{"role": "user", "content": "hi"}])
        s.keep_picture("a.png", png_bytes())
        with mock.patch.object(gui, "remove_tree", side_effect=RuntimeError("locked")):
            st, r = self.call("POST", f"/api/sessions/{s.id}/delete", {})
        self.assertEqual(st, 409, r)
        self.assertIn(s.id, [x["id"] for x in self.call("GET", "/api/sessions")[1]["sessions"]])
        self.assertTrue(os.path.isfile(s.meta_file) and os.path.isfile(s.file))
        self.assertFalse(gui.REGISTRY.get(s.id).deleted)
        st, _ = self.call("POST", f"/api/sessions/{s.id}/delete", {})
        self.assertEqual(st, 200)
        self.assertEqual(os.listdir(gui.SESSIONS), [])

    def test_a_copy_that_fails_leaves_nothing_behind(self):
        """A failed copy would otherwise keep private pictures and half a conversation on disk,
        under a name no list shows."""
        s = self.idle_session([{"role": "user", "content": "hi"}])
        s.keep_picture("a.png", png_bytes())
        before = sorted(os.listdir(gui.SESSIONS))

        def half_done(src, dst):
            os.makedirs(dst)
            with open(os.path.join(dst, "half"), "w") as f:
                f.write("x")
            raise OSError("disk full")
        with mock.patch.object(gui.shutil, "copytree", side_effect=half_done):
            self.assertEqual(self.call("POST", f"/api/sessions/{s.id}/copy", {})[0], 409)
        self.assertEqual(sorted(os.listdir(gui.SESSIONS)), before)
        with mock.patch.object(gui.Session, "save_meta", side_effect=OSError("disk full")):   # after the files were made
            self.assertEqual(self.call("POST", f"/api/sessions/{s.id}/copy", {})[0], 409)
        self.assertEqual(sorted(os.listdir(gui.SESSIONS)), before)


if __name__ == "__main__":
    unittest.main()
