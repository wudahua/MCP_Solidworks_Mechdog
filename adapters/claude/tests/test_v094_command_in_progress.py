"""Offline static checks for v0.9.4 CommandInProgress scope & GetComponentByName O(1) lookup."""

import os
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


class TestV094CommandInProgress(unittest.TestCase):
    def _read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_command_in_progress_wired_in_service_and_controller(self):
        svc = self._read("execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.cs")
        ctrl = self._read("execution", "solidworks", "SolidworksExecution", "Controllers", "ToolController.cs")
        asm = self._read("execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Assembly.cs")
        self.assertIn("TrySetCommandInProgress", svc)
        self.assertIn("_solidWorks.CommandInProgress", svc)
        self.assertIn("TrySetCommandInProgress(true)", ctrl)
        self.assertIn("TrySetCommandInProgress(false)", ctrl)
        self.assertIn("asm.GetComponentByName(name)", asm)


if __name__ == "__main__":
    unittest.main()
