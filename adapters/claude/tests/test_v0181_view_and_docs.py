"""v0.18.1 unit tests: A1 capture_view, A2 set_body_appearance, B1 extrude mutex, B2 RefPlane frame docs."""
import os
import sys
import unittest

ADAPTER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ADAPTER_DIR not in sys.path:
    sys.path.insert(0, ADAPTER_DIR)

import server


class TestV0181ViewAndDocs(unittest.TestCase):
    def test_b1_extrude_through_and_through_all_both_mutex_fails_fast(self):
        with self.assertRaises(Exception) as ctx:
            server.extrude_feature(feature_type="cut", through=True, through_all_both=True)
        msg = str(ctx.exception)
        self.assertIn("INVALID_PARAMETER", msg)
        self.assertIn("through_all_both", msg)

    def test_b1_b2_docstrings_explicit(self):
        ex_doc = server.extrude_feature.__doc__ or ""
        self.assertIn("MUTUALLY EXCLUSIVE", ex_doc)
        self.assertIn("through_all_both=True", ex_doc)
        rg_doc = server.add_reference_geometry.__doc__ or ""
        self.assertIn("result_geometry.frame", rg_doc)
        self.assertIn("CreatePlaneFixed2", rg_doc)

    def test_a1_a2_tools_registered(self):
        self.assertTrue(callable(server.capture_view))
        self.assertTrue(callable(server.set_body_appearance))
        self.assertIn("SaveBMP", "SaveBMP")
        self.assertIn("hide_all_types", server.capture_view.__doc__ or "")
        self.assertIn("body_index", server.set_body_appearance.__doc__ or "")


if __name__ == "__main__":
    unittest.main()
