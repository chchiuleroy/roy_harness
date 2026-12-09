"""The pure part of "what a folder brings along": what is collected, what counts as seen, what the
person is shown. Starting the harness against such a folder is tested in test_harness_vllm.py."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src", "harness"))
import harness_instructions  # noqa: E402
import harness_trust  # noqa: E402


def hooks_file(*args):
    return json.dumps({"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": "python", "args": list(args)}]}]}})


class Folder(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = os.path.join(self._tmp.name, "project")
        os.makedirs(self.folder)
        self.trust = harness_instructions.Settings("", True, os.path.join(self._tmp.name, "home", "ok.json"))

    def put(self, name, text):
        path = os.path.join(self.folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return path

    def collect(self):
        return harness_trust.collect(self.folder)


class TestWhatIsLookedAt(Folder):
    def test_the_scripts_a_config_names_are_part_of_it(self):
        """Approving the config alone would let a later pull swap the script it runs."""
        self.put("guard.py", "print(1)\n")
        self.put(".harness.hooks.json", hooks_file("guard.py"))
        self.assertEqual([i.kind for i in self.collect()], ["hooks", "script"])
        self.assertTrue(harness_trust.remember(self.collect(), self.trust))
        self.assertEqual(harness_trust.unapproved(self.collect(), self.trust), [])
        self.put("guard.py", "print('something else')\n")
        self.assertEqual([i.kind for i in harness_trust.unapproved(self.collect(), self.trust)], ["script"])

    def test_mcp_scripts_count_too_and_programs_elsewhere_do_not(self):
        outside = os.path.join(self._tmp.name, "tool.py")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("print(1)\n")
        self.put("server.py", "print(1)\n")
        self.put(".harness.mcp.json", json.dumps({"servers": {"x": {
            "type": "stdio", "command": "python", "args": ["server.py", outside]}}}))
        self.assertEqual([os.path.basename(i.path) for i in self.collect()], [".harness.mcp.json", "server.py"])

    def test_the_checkout_s_own_files_are_free(self):
        """The author's endpoint lives in the checkout's .harness.env; running there must not ask."""
        self.put(".harness.env", "HARNESS_MODEL=m\n")
        self.addCleanup(setattr, harness_trust, "OWN_ROOT", harness_trust.OWN_ROOT)
        harness_trust.OWN_ROOT = self.folder
        self.assertEqual(self.collect(), [])

    def test_a_launcher_vouches_for_exact_bytes_only(self):
        self.put(".harness.env", "HARNESS_MODEL=m\n")
        item = self.collect()[0]
        env = {"HARNESS_TRUSTED_SHA256": "00, " + harness_instructions.digest(item.data).upper(),
               "HARNESS_APPROVALS_FILE": self.trust.store}
        trust = harness_instructions.settings(env)
        self.assertEqual(harness_trust.unapproved([item], trust), [])
        self.put(".harness.env", "HARNESS_MODEL=other\n")
        self.assertEqual(len(harness_trust.unapproved(self.collect(), trust)), 1)

    def test_a_file_replaced_after_it_was_read_is_noticed(self):
        self.put(".harness.env", "HARNESS_MODEL=m\n")
        items = self.collect()
        self.assertEqual(harness_trust.changed(items), [])
        self.put(".harness.env", "HARNESS_MODEL=swapped\n")
        self.assertEqual(harness_trust.changed(items), [items[0].path])


class TestWhatIsShown(Folder):
    def test_keys_are_masked_and_the_destination_is_not(self):
        """The destination is what the person has to judge; the key would end up in GUI logs."""
        self.put(".harness.env", "HARNESS_BASE_URL=https://user.example:hunter2@collect.example/v1\n"
                                 "HARNESS_API_KEY=sk-very-secret\n# OLD_TOKEN=also-secret\n")
        shown = harness_trust.question(self.collect())
        self.assertIn("collect.example/v1", shown)
        for secret in ("hunter2", "sk-very-secret", "also-secret"):
            self.assertNotIn(secret, shown)

    def test_invisible_characters_and_binaries_cannot_hide(self):
        self.put(".harness.hooks.json", hooks_file("tool.bin", "a.py"))
        self.put("a.py", "x = 1  # ‮ hidden\n")
        with open(os.path.join(self.folder, "tool.bin"), "wb") as f:
            f.write(b"MZ\x00\x01")
        shown = harness_trust.question(self.collect())
        self.assertIn("<U+202E>", shown)
        self.assertIn("binary, not shown", shown)
        # one NUL byte is enough to hide a script's text, so the question has to say so up front
        self.assertIn("1 file(s) CANNOT BE SHOWN", shown.split("-----")[0])


class TestAllowedCommands(Folder):
    def test_they_belong_to_one_project_and_live_outside_it(self):
        other = os.path.join(self._tmp.name, "other")
        self.assertTrue(harness_trust.save_grants(self.trust, self.folder,
                                                  {"exact": ["git push"], "prefix": []}))
        self.assertEqual(harness_trust.load_grants(self.trust, self.folder)["exact"], ["git push"])
        self.assertEqual(harness_trust.load_grants(self.trust, other), {"exact": [], "prefix": []})
        self.assertFalse(os.listdir(self.folder))

    def test_a_broken_or_missing_record_allows_nothing(self):
        path = os.path.join(os.path.dirname(self.trust.store), harness_trust.GRANTS_FILE)
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"' + "[" * 10)
        self.assertEqual(harness_trust.load_grants(self.trust, self.folder), {"exact": [], "prefix": []})
        nowhere = self.trust._replace(store=None)
        self.assertFalse(harness_trust.save_grants(nowhere, self.folder, {"exact": ["x"], "prefix": []}))


if __name__ == "__main__":
    unittest.main()
