import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class TestAnalyzeNear(unittest.TestCase):
    def test_normalized_before_dispatch(self):
        with patch.object(server, "_call") as dispatch:
            for point in ([1, 2, -3], "[1,2,-3]", "1, 2, -3"):
                server.analyze_model("edges", near=point)
                params = dispatch.call_args.args[1]
                self.assertEqual(json.loads(params["near"]), [1, 2, -3])
                self.assertEqual(params["k"], 50)
            server.analyze_model("faces", near="0,0,0", k=3)
            self.assertEqual(dispatch.call_args.args[1]["k"], 3)
            server.analyze_model("edges")
            self.assertEqual(dispatch.call_args.args[1]["k"], 0)

    def test_invalid_near_never_dumps_all_edges(self):
        with patch.object(server, "_call") as dispatch:
            for point in ([], "1,2", "1,2,nan", "[1,2,3,4]", "bad", [0, 1, True]):
                with self.assertRaisesRegex(server.ToolError, "INVALID_PARAMETER"):
                    server.analyze_model("edges", near=point)
            dispatch.assert_not_called()
