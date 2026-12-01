"""Shared test helpers (no test cases here)."""
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


def _make_writable_and_retry(func, path, _exc):
    """cas.py stores blobs read-only, and Windows will not delete a read-only file."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path):
    """Remove a test folder. `rmtree(path, ignore_errors=True)` silently kept folders that held a read-only blob, an open database or a path longer
    than 260 characters; about 548,000 of them piled up in the system temp folder. Those three are handled here. A folder that still cannot be
    removed (for instance one a child process still holds) is reported on stderr instead of failing the test that is already over."""
    from kb import pathsafe
    path = os.path.abspath(path)
    # The folder's own path is short but the paths inside it may not be, and pathsafe.long_path only prefixes a path that is itself long: always prefix.
    if os.name == "nt" and not path.startswith(pathsafe.EXTENDED):
        if path.startswith(chr(92) * 2):                                  # a temp folder on a network share needs the UNC form of the prefix
            path = pathsafe.EXTENDED + "UNC" + path[1:]
        else:
            path = pathsafe.EXTENDED + path
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_make_writable_and_retry)
        else:
            shutil.rmtree(path, onerror=_make_writable_and_retry)
    except OSError as e:
        # ASCII only: the OS error text is localized (cp950 on this machine) and verify.py reads the child's output as UTF-8
        print(f"kb test folder not removed: {ascii(path)} ({type(e).__name__}, errno {e.errno}, winerror {getattr(e, 'winerror', None)})", file=sys.stderr)


def _clean_up(testcase, path):
    # Cleanups run last-in-first-out, and this one is registered after DbTestCase.setUp registered the connection closing, so it would run first and
    # find the database still open. Close the test's connections here, before removing the folder (closing twice is harmless).
    for conn in getattr(testcase, "_conns", []):
        conn.close()
    remove_tree(path)


def tmpdir(testcase):
    d = tempfile.mkdtemp(prefix="kb_test_")
    testcase.addCleanup(_clean_up, testcase, d)
    return d


class DbTestCase(__import__("unittest").TestCase):
    """Closes every sqlite connection a test opens (Windows cannot delete a database that is still open)."""

    def setUp(self):
        from kb import db
        if not hasattr(self, "_conns"):                  # a test that calls self.setUp() again (one per sub-test) must keep the earlier connections
            self._conns = []
        original = db.connect

        def tracking(*a, **k):
            c = original(*a, **k)
            self._conns.append(c)
            return c
        db.connect = tracking
        self.addCleanup(setattr, db, "connect", original)
        self.addCleanup(lambda: [c.close() for c in self._conns])


def approved_proposal(conn, proposal_id, kind="delete", by="roy", override=0, diff="{}"):
    """A proposal that went through the legal path (pending, then an approval row, then 'approved'), written directly: for tests of the layers
    below review. Does nothing if the proposal already exists."""
    if conn.execute("SELECT 1 FROM proposals WHERE proposal_id=?", (proposal_id,)).fetchone():
        return
    conn.execute("INSERT INTO proposals(proposal_id,kind,diff_json,requested_by,state,created_at) VALUES (?,?,?,?, 'pending', 't')",
                 (proposal_id, kind, diff, by))
    conn.execute("INSERT INTO approvals(approval_id,proposal_id,approved_by,at,override_protected) VALUES (?,?,?, 't', ?)",
                 ("ap_" + proposal_id[3:], proposal_id, by, override))
    conn.execute("UPDATE proposals SET state='approved' WHERE proposal_id=?", (proposal_id,))


def run_py(code, env_extra=None, check=False):
    env = dict(os.environ, PYTHONPATH=SRC, PYTHONUTF8="1")
    env.pop("KB_FAULT", None)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=check)


def db_fingerprint(conn):
    """Hash of schema plus every row of every table, plus user_version: 'the database did not change'."""
    h = hashlib.sha256()
    h.update(str(conn.execute("PRAGMA user_version").fetchone()[0]).encode())
    for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name").fetchall():
        h.update(f"{name}|{sql}".encode())
        if conn.execute("SELECT type FROM sqlite_master WHERE name=?", (name,)).fetchone()[0] == "table":
            for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall():
                h.update(repr(row).encode())
    return h.hexdigest()


class FakeEmbedder:
    """A deterministic stand-in for the embedding backend: a hashed bag of words over `dim` dimensions, unit length. `concepts` maps words to a
    shared concept word, which is how a test makes two different words 'semantically close' (a stand-in for synonyms). Records its calls."""

    def __init__(self, dim=64, concepts=None, model="fake-model", instruction="find passages"):
        from kb import embedder
        self.dim, self.concepts, self.instruction, self.model = dim, dict(concepts or {}), instruction, model
        self._identity = embedder.Identity(model, hashlib.sha256(model.encode()).hexdigest(), dim, "last", instruction)
        self.document_calls, self.query_calls = [], []

    @property
    def identity(self):
        return self._identity

    def _vec(self, text):
        import re

        import numpy as np
        v = np.zeros(self.dim, dtype=np.float32)
        for tok in re.findall(r"\w+", text.lower()):
            tok = self.concepts.get(tok, tok)
            h = hashlib.sha256(tok.encode()).digest()
            v[int.from_bytes(h[:4], "big") % self.dim] += 1.0 if h[4] & 1 else -1.0
        n = float(np.linalg.norm(v))
        if n == 0:
            v[0] = 1.0
            n = 1.0
        return v / n

    def embed_documents(self, texts):
        import numpy as np
        self.document_calls.append(list(texts))
        return np.stack([self._vec(t) for t in texts]) if texts else np.zeros((0, self.dim), dtype=np.float32)

    def embed_query(self, text):
        self.query_calls.append(text)
        return self._vec(text)
