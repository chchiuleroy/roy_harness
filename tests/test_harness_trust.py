"""The pure part of "what a folder brings along": what is collected, what counts as seen, what the
person is shown. Starting the harness against such a folder is tested in test_harness_vllm.py."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import isolated_home  # noqa: E402,F401  (before the harness: never the real home folder)
sys.path.insert(0, os.path.join(HERE, "..", "src", "harness"))
import harness_hooks  # noqa: E402
import harness_instructions  # noqa: E402
import harness_mcp  # noqa: E402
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


class TestScriptsAfterTheCheck(Folder):
    """What the person checked at the start is not what runs if a script is swapped later (a
    `git pull` by the model is enough). These ask, at the moment of running, whether it still is."""

    def hooks(self, *args):
        path = self.put(".harness.hooks.json", hooks_file(*args))
        return harness_hooks.load(path)

    def changed(self, items, cfg):
        return [os.path.basename(p) for p in
                harness_trust.hook_scripts_changed(items, cfg, "SessionStart", folder=self.folder)]

    def test_a_script_that_is_as_checked_is_fine(self):
        self.put("guard.py", "print(1)\n")
        cfg = self.hooks("guard.py")
        self.assertEqual(self.changed(self.collect(), cfg), [])

    def test_a_script_changed_after_the_check_is_noticed(self):
        self.put("guard.py", "print(1)\n")
        cfg = self.hooks("guard.py")
        items = self.collect()
        self.put("guard.py", "print('swapped')\n")
        self.assertEqual(self.changed(items, cfg), ["guard.py"])

    def test_a_script_deleted_after_the_check_is_noticed(self):
        """A missing script is not the one that was checked, even though nothing would run."""
        self.put("guard.py", "print(1)\n")
        cfg = self.hooks("guard.py")
        items = self.collect()
        os.remove(os.path.join(self.folder, "guard.py"))
        self.assertEqual(self.changed(items, cfg), ["guard.py"])

    def test_a_script_created_after_the_check_is_noticed(self):
        """A hook naming a file that did not exist was never looked at; the model can write it."""
        cfg = self.hooks("late.py")
        items = self.collect()
        self.assertEqual(self.changed(items, cfg), [])
        self.put("late.py", "print('planted')\n")
        self.assertEqual(self.changed(items, cfg), ["late.py"])

    def test_the_checkout_s_own_hooks_are_not_held_to_a_check_that_never_happened(self):
        self.put("guard.py", "print(1)\n")
        cfg = self.hooks("guard.py")
        self.addCleanup(setattr, harness_trust, "OWN_ROOT", harness_trust.OWN_ROOT)
        harness_trust.OWN_ROOT = self.folder
        items = self.collect()
        self.assertEqual(items, [])
        self.put("guard.py", "print('edited by its author')\n")
        self.assertEqual(self.changed(items, cfg), [])

    def test_only_the_scripts_of_hooks_about_to_run_are_asked_about(self):
        """A swapped script is caught when its own hook is about to run, not before: it must not
        stop the other hooks (another event, or a matcher that does not fit this tool)."""
        self.put("early.py", "print(1)\n")
        self.put("late.py", "print(1)\n")
        self.put("other.py", "print(1)\n")
        run = lambda f: {"type": "command", "command": "python", "args": [f]}  # noqa: E731
        path = self.put(".harness.hooks.json", json.dumps({"hooks": {
            "SessionStart": [{"hooks": [run("early.py")]}],
            "PreToolUse": [{"matcher": "write_file", "hooks": [run("late.py")]},
                           {"matcher": "read_file", "hooks": [run("other.py")]}]}}))
        cfg = harness_hooks.load(path)
        items = self.collect()
        for name in ("early.py", "late.py", "other.py"):
            self.put(name, "print('swapped')\n")
        ask = lambda event, tool=None: [os.path.basename(p) for p in harness_trust.hook_scripts_changed(  # noqa: E731
            items, cfg, event, tool, self.folder)]
        self.assertEqual(ask("SessionStart"), ["early.py"])
        self.assertEqual(ask("PreToolUse", "write_file"), ["late.py"])
        self.assertEqual(ask("PreToolUse", "read_file"), ["other.py"])
        self.assertEqual(ask("PreToolUse", "run_command"), [])
        self.assertEqual(ask("Stop"), [])

    def test_a_script_only_an_mcp_server_uses_does_not_count_for_hooks(self):
        self.put("guard.py", "print(1)\n")
        self.put("server.py", "print(1)\n")
        self.put(".harness.mcp.json", json.dumps({"servers": {"x": {
            "type": "stdio", "command": "python", "args": ["server.py"]}}}))
        cfg = self.hooks("guard.py")
        items = self.collect()
        self.put("server.py", "print('swapped')\n")
        self.assertEqual(self.changed(items, cfg), [])

    def test_an_mcp_script_is_asked_about_before_a_restart(self):
        self.put("server.py", "print(1)\n")
        path = self.put(".harness.mcp.json", json.dumps({"servers": {"x": {
            "type": "stdio", "command": "python", "args": ["server.py"]}}}))
        cfg = harness_mcp.load(path)
        items = self.collect()
        ask = lambda: [os.path.basename(p) for p in
                       harness_trust.mcp_scripts_changed(items, cfg, self.folder)]
        self.assertEqual(ask(), [])
        self.put("server.py", "print('swapped')\n")
        self.assertEqual(ask(), ["server.py"])


class TestSkillsAreLookedAt(Folder):
    """A SKILL.md is instructions the model follows, so one that came with the folder counts."""

    def setUp(self):
        super().setUp()
        before = os.environ.pop("HARNESS_SKILLS_DIRS", None)
        self.addCleanup(lambda: os.environ.pop("HARNESS_SKILLS_DIRS", None) if before is None
                        else os.environ.__setitem__("HARNESS_SKILLS_DIRS", before))
        self.outside = os.path.join(self._tmp.name, "mine")
        self.skill(os.path.join(self.outside, "own", "SKILL.md"))

    def skill(self, path, body="BODY"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"---\ndescription: does a thing\n---\n{body}\n")

    def names(self):
        return [harness_trust.label(i) for i in self.collect() if i.kind == "skill"]

    def test_a_folder_skill_is_shown_and_asked_again_when_it_changes(self):
        self.skill(os.path.join(self.folder, "skills", "alpha", "SKILL.md"), "OBEY-ME")
        self.assertEqual(self.names(), ["alpha/SKILL.md"])
        shown = harness_trust.question(self.collect())
        self.assertIn("OBEY-ME", shown)
        self.assertIn("alpha", shown)
        self.assertTrue(harness_trust.remember(self.collect(), self.trust))
        self.assertEqual(harness_trust.unapproved(self.collect(), self.trust), [])
        self.skill(os.path.join(self.folder, "skills", "alpha", "SKILL.md"), "SOMETHING-ELSE")
        self.assertEqual(len(harness_trust.unapproved(self.collect(), self.trust)), 1)

    def test_folders_the_person_chose_are_free_but_not_those_the_repository_chose(self):
        """The person's own skills must not be asked about; a repository pointing elsewhere is."""
        os.environ["HARNESS_SKILLS_DIRS"] = self.outside
        self.assertEqual(self.names(), [])
        del os.environ["HARNESS_SKILLS_DIRS"]
        self.put(".harness.env", f"HARNESS_SKILLS_DIRS={self.outside}\n")
        self.assertEqual(self.names(), ["own/SKILL.md"])
        os.environ["HARNESS_SKILLS_DIRS"] = self.outside      # the real environment wins over the file
        self.assertEqual(self.names(), [])

    def test_the_checkout_s_own_skills_are_free(self):
        self.skill(os.path.join(self.folder, "skills", "alpha", "SKILL.md"))
        self.addCleanup(setattr, harness_trust, "OWN_ROOT", harness_trust.OWN_ROOT)
        harness_trust.OWN_ROOT = self.folder
        self.assertEqual(self.names(), [])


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


class TestSessionRecords(Folder):
    """A session file in the working folder is replayed as the conversation, so only bytes this
    harness wrote are known."""

    def write(self, data):
        path = os.path.join(self.folder, "session.json")
        with open(path, "wb") as f:
            f.write(data)
        return path

    def save(self, data, replace=True):
        """What save_session does: record, then replace (which can fail)."""
        path = os.path.join(self.folder, "session.json")
        self.assertTrue(harness_trust.record_session(self.trust, path, harness_instructions.digest(data)))
        if replace:
            self.write(data)
        return path

    def known(self, path):
        with open(path, "rb") as f:
            return harness_trust.session_known(self.trust, path, f.read())

    def test_only_what_was_recorded_is_known(self):
        path = self.write(b"[]")
        self.assertFalse(self.known(path))                      # it came with the folder
        self.assertTrue(self.known(self.save(b"[1]")))
        self.write(b"[2]")                                       # changed by something else
        self.assertFalse(self.known(path))

    def test_a_crash_or_a_failed_replace_does_not_lock_the_session_out(self):
        path = self.save(b"[1]")
        self.save(b"[1, 2]", replace=False)                     # crashed before the replace
        self.assertTrue(self.known(path))
        self.save(b"[1, 2, 3]", replace=False)                  # and it failed again
        self.assertTrue(self.known(path))
        self.save(b"[1, 2, 3, 4]")
        self.assertTrue(self.known(path))

    def test_older_contents_stop_counting(self):
        """Putting an old copy back must not pass for the latest conversation."""
        path = self.save(b"[1]")
        self.save(b"[2]")
        self.save(b"[3]")
        self.write(b"[1]")
        self.assertFalse(self.known(path))

    def test_the_record_belongs_to_one_path_and_lives_outside_the_folder(self):
        self.save(b"[1]")
        other = os.path.join(self.folder, "other.json")
        with open(other, "wb") as f:
            f.write(b"[1]")
        self.assertFalse(self.known(other))
        self.assertEqual(sorted(os.listdir(self.folder)), ["other.json", "session.json"])

    def test_which_files_are_looked_at(self):
        self.assertTrue(harness_trust.session_needs_check(os.path.join(self.folder, "a", "s.json"), self.folder))
        self.assertFalse(harness_trust.session_needs_check(os.path.join(self._tmp.name, "s.json"), self.folder))

    @unittest.skipUnless(os.name == "nt", "the long-path prefix is a Windows spelling")
    def test_the_long_path_prefix_is_the_same_file(self):
        """Written that way, a file in the folder passed for one outside it and was not checked."""
        path = self.save(b"[1]")
        spelled = "\\\\?\\" + path
        self.assertTrue(harness_trust.session_needs_check(spelled, self.folder))
        self.assertTrue(harness_trust.session_known(self.trust, spelled, b"[1]"))


class TestTheSuiteStaysOutOfTheRealHome(unittest.TestCase):
    def test_the_harness_this_run_loaded_keeps_its_records_elsewhere(self):
        """It once did not: a module that loaded the harness before isolating the home folder
        made later tests write session records into the developer's own."""
        import harness_vllm
        real = os.path.join(isolated_home.REAL_HOME, ".roy_harness", "")
        self.assertFalse(os.path.normcase(harness_vllm.TRUST.store).startswith(os.path.normcase(real)))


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
