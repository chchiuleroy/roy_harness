"""A test run must not touch the real home folder: the harness keeps approvals, allowed commands
and session records there. Import this before the harness; child processes inherit it.

harness_vllm settles where its records go when it is imported, and a full run imports every test
module before running any: so the FIRST module that loads the harness has to import this first.
test_harness_trust checks that it did."""
import atexit
import os
import shutil
import tempfile

REAL_HOME = os.path.expanduser("~")
HOME = tempfile.mkdtemp(prefix="harness-test-home-")
os.environ["USERPROFILE"] = os.environ["HOME"] = HOME
atexit.register(shutil.rmtree, HOME, ignore_errors=True)
