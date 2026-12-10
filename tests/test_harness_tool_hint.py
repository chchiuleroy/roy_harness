"""When a model calls a tool that does not exist, the error names the tools it probably meant.

Seen with a real model: it garbled the server part of a name (svc__svc_00_echo for svc__echo),
was told only "unknown tool", and often invented another one. Each docstring says WHY.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import isolated_home  # noqa: E402,F401  (before the harness: never the real home folder)
sys.path.insert(0, os.path.join(HERE, "..", "src", "harness"))
import harness_vllm as hv  # noqa: E402
from test_harness_mcp import McpBase  # noqa: E402


class TestUnknownToolNamesSimilarOnes(McpBase):
    def setUp(self):
        super().setUp()
        self._fill = os.environ.get("FILL_N")
        self._defer = (hv.TOOL_DEFER, set(hv.LOADED))
        self.era("legacy", FILL_N="30")
        hv.MCP = self.connect({"svc": self.stdio(env=["FAKE_MCP_ERA", "FILL_N"])})
        hv.TOOL_DEFER = "0"
        self.assertIn("svc__echo", hv.MCP.names())
        self.assertIn("svc__svc_00_lookup", hv.MCP.names())        # the 30 look-alikes are there

    def tearDown(self):
        hv.TOOL_DEFER = self._defer[0]
        hv.LOADED.clear()
        hv.LOADED.update(self._defer[1])
        if self._fill is None:
            os.environ.pop("FILL_N", None)
        else:
            os.environ["FILL_N"] = self._fill
        super().tearDown()

    def test_a_garbled_server_part_is_answered_with_the_real_name_and_not_the_look_alikes(self):
        """The three names the real model invented. Naming the 30 look-alikes beside the right one
        would push it back towards the wrong tool."""
        for invented in ("svc__svc_00_echo", "svc__svc_echo", "svc__svc__echo"):
            out = hv.execute_tool(invented, {"text": "x"})
            self.assertEqual(out, f"ERROR: unknown tool {invented}. Did you mean: svc__echo?")

    def test_a_misspelt_built_in_is_answered_too(self):
        """Typos are the ordinary case, with or without MCP."""
        out = hv.execute_tool("read_flie", {"path": "x"})
        self.assertIn("Did you mean: read_file", out)

    def test_nothing_similar_leaves_the_message_as_it_was(self):
        """A guess with no ground is worse than none."""
        self.assertEqual(hv.execute_tool("frobnicate", {}), "ERROR: unknown tool frobnicate")

    def test_a_subagent_is_not_pointed_at_a_tool_it_cannot_call(self):
        """MCP tools are refused to subagents, so naming one would only cost another round."""
        self.assertEqual(hv.execute_tool("svc__svc_echo", {}, depth=1), "ERROR: unknown tool svc__svc_echo")

    def test_a_tool_that_is_listed_but_not_loaded_is_still_named(self):
        """With deferred loading the right name is in the menu, not in the tool list."""
        hv.TOOL_DEFER = "1"
        hv.LOADED.clear()
        self.assertIn("Did you mean: svc__echo?", hv.execute_tool("svc__svc_echo", {}))

    def test_sharing_only_the_object_word_is_not_a_reason_to_suggest(self):
        """delete_file ends like write_file and means something else; so do two tools that act on
        a user. Pointing there could turn one action into another."""
        self.assertEqual(hv.execute_tool("delete_file", {}), "ERROR: unknown tool delete_file")
        self.assertEqual(hv.execute_tool("svc__run_lookup", {}), "ERROR: unknown tool svc__run_lookup")

    def test_at_most_three_names_and_a_huge_name_is_not_compared(self):
        """The hint goes back to the model every time, so it must not grow with the catalog; and
        a model can send a name of any length, which is then not compared (the message repeats the
        name itself, as it did before there was a hint)."""
        close = hv.execute_tool("svc__svc_0_lookup", {})              # a typo near ten of the fillers
        self.assertEqual(close.split("Did you mean: ")[1].count("__"), 3, close)
        hv.MCP = self.connect({a: self.stdio(env=["FAKE_MCP_ERA", "FILL_N"]) for a in ("a1", "a2", "a3", "a4")})
        same = hv.execute_tool("crm__echo", {})                       # four servers have an echo
        self.assertEqual(same.split("Did you mean: ")[1].count("__"), 3, same)
        huge = "x" * 5000 + "_echo"
        self.assertEqual(hv.execute_tool(huge, {}), f"ERROR: unknown tool {huge}")


if __name__ == "__main__":
    unittest.main()
