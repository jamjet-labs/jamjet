"""Check the example's compiled configuration without network access."""

import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "research_brief", Path(__file__).resolve().parents[1] / "research_brief.py"
)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ResearchBriefTest(unittest.TestCase):
    def test_streaming_configuration(self) -> None:
        kind = module.build_workflow()["nodes"]["analyze_sources"]["kind"]
        self.assertEqual(kind["mode"], "streaming")
        self.assertEqual(kind["budget"], {"max_cost_usd": 2.0})
        self.assertEqual(kind["timeout_ms"], 60000)
        self.assertEqual(kind["input_mapping"], {"sources": "research_sources"})
        self.assertEqual(kind["output_key"], "analysis")


if __name__ == "__main__":
    unittest.main()
