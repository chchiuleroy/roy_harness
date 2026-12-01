"""tmpdir() must leave nothing behind, on Windows too.

Four things made `shutil.rmtree(d, ignore_errors=True)` silently keep the folder there, and about 548,000 `kb_test_*` folders (some 100 GB) piled up in
the system temp folder before this was fixed:
  * a test's sqlite connection was still open when the folder was removed (cleanups run last-in-first-out, and `tmpdir` is called after
    `DbTestCase.setUp` registered the connection closing), and Windows cannot delete a database that is open;
  * `cas.py` stores blobs read-only, and Windows cannot delete a read-only file;
  * a test that calls `self.setUp()` again per sub-test made `DbTestCase` forget the connections of the earlier rounds;
  * Windows cannot delete paths longer than 260 characters without the extended-length prefix.
Each test below runs a small throw-away test case through a nested runner, with the temp folder pointed at a private base folder, and requires the
base folder to be empty afterwards."""
import io
import os
import stat
import tempfile
import unittest
from unittest import mock

from kb import db, pathsafe

from .support import DbTestCase, tmpdir


def _force_rmtree(path):
    """This test's own tidy-up. It does not use the code under test, so a failing run does not litter the temp folder either."""
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                os.chmod(os.path.join(root, name), stat.S_IWRITE)
            except OSError:
                pass
    import shutil
    shutil.rmtree(path, True)


class TmpdirLeavesNothing(unittest.TestCase):
    def left_behind(self, case_class):
        base = tempfile.mkdtemp(prefix="kb_tmpdir_check_")
        self.addCleanup(_force_rmtree, base)
        with mock.patch.object(tempfile, "tempdir", base):          # `tmpdir` creates its folders under `base`
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(case_class)
            result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)       # the nested test itself must have passed
        self.assertEqual(result.testsRun, 1)
        return os.listdir(base)

    def test_a_folder_with_an_open_database_connection_is_removed(self):
        class Case(DbTestCase):
            def test_it(self):
                d = tmpdir(self)                                      # registered after the connection-closing cleanup of DbTestCase.setUp
                conn = db.connect(os.path.join(d, "kb.db"))
                conn.execute("CREATE TABLE t(x)")

        self.assertEqual(self.left_behind(Case), [])

    def test_a_folder_with_a_read_only_file_is_removed(self):
        class Case(unittest.TestCase):
            def test_it(self):
                d = tmpdir(self)
                path = os.path.join(d, "blobs", "ab", "blob")
                os.makedirs(os.path.dirname(path))
                with open(path, "wb") as f:
                    f.write(b"x")
                os.chmod(path, stat.S_IREAD)                          # what cas.py does to every blob

        self.assertEqual(self.left_behind(Case), [])

    def test_every_round_of_a_test_that_calls_setUp_again_is_removed(self):
        class Case(DbTestCase):
            def test_it(self):
                for _ in range(2):                                    # test_commit's kill-point tests do this, once per sub-test
                    self.setUp()
                    d = tmpdir(self)
                    db.connect(os.path.join(d, "kb.db"))

        self.assertEqual(self.left_behind(Case), [])

    def test_a_folder_with_paths_longer_than_260_characters_is_removed(self):
        class Case(unittest.TestCase):
            def test_it(self):
                deep = tmpdir(self)                                   # the folder's own path is short; only the paths inside it are not
                for _ in range(12):
                    deep = os.path.join(deep, "d" * 25)
                os.makedirs(pathsafe.long_path(deep))
                with open(pathsafe.long_path(os.path.join(deep, "leaf.txt")), "wb") as f:
                    f.write(b"x")

        self.assertEqual(self.left_behind(Case), [])


if __name__ == "__main__":
    unittest.main()
