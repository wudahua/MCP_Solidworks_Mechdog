"""Offline unit tests for scripts/cad_doctor.py and scripts/register_mcp.py."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_TESTS_DIR)))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import cad_doctor  # noqa: E402
import register_mcp  # noqa: E402


class CadDoctorTests(unittest.TestCase):
    def test_d1_python_ok_and_missing_pkg_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            venv_py = os.path.join(tmp, ".venv", "Scripts", "python.exe")
            os.makedirs(os.path.dirname(venv_py), exist_ok=True)
            with open(venv_py, "w", encoding="utf-8") as fh:
                fh.write("")

            ok_res = cad_doctor.check_python_venv(
                tmp,
                _probe_fn=lambda p: {
                    "python_exe": p,
                    "python_version": "3.12.1",
                    "version_tuple": [3, 12, 1],
                    "packages": {"mcp": "2.3.0", "pydantic": "2.11.0", "httpx": "0.28.1"},
                },
            )
            self.assertEqual(ok_res.status, cad_doctor.STATUS_OK)

            fail_res = cad_doctor.check_python_venv(
                tmp,
                _probe_fn=lambda p: {
                    "python_exe": p,
                    "python_version": "3.12.1",
                    "version_tuple": [3, 12, 1],
                    "packages": {"mcp": "1.9.0", "pydantic": "2.11.0", "httpx": "0.28.1"},
                },
            )
            self.assertEqual(fail_res.status, cad_doctor.STATUS_FAIL)
            self.assertIn("mcp", fail_res.summary)

    def test_d1_missing_optional_capability_packages_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            venv_py = os.path.join(tmp, ".venv", "Scripts", "python.exe")
            os.makedirs(os.path.dirname(venv_py), exist_ok=True)
            with open(venv_py, "w", encoding="utf-8") as fh:
                fh.write("")

            warn_res = cad_doctor.check_python_venv(
                tmp,
                _probe_fn=lambda p: {
                    "python_exe": p,
                    "python_version": "3.12.1",
                    "version_tuple": [3, 12, 1],
                    "packages": {"mcp": "2.3.0", "pydantic": "2.11.0", "httpx": "0.28.1"},
                    "optional_packages": {"ezdxf": None, "quiddity": "0.7.3", "crosscad-ir": None},
                },
            )
            self.assertEqual(warn_res.status, cad_doctor.STATUS_WARN)
            self.assertIn("ezdxf", warn_res.summary)
            self.assertIn("crosscad-ir", warn_res.summary)
            self.assertNotIn("quiddity", warn_res.summary)

            ok_res = cad_doctor.check_python_venv(
                tmp,
                _probe_fn=lambda p: {
                    "python_exe": p,
                    "python_version": "3.12.1",
                    "version_tuple": [3, 12, 1],
                    "packages": {"mcp": "2.3.0", "pydantic": "2.11.0", "httpx": "0.28.1"},
                    "optional_packages": {"ezdxf": "1.4.5", "quiddity": "0.7.3", "crosscad-ir": "1.2.1"},
                },
            )
            self.assertEqual(ok_res.status, cad_doctor.STATUS_OK)
            self.assertIn("ezdxf==1.4.5", ok_res.summary)
            self.assertIn("crosscad-ir==1.2.1", ok_res.summary)

    def test_unified_requirements_single_source_of_truth(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        with open(os.path.join(repo_root, "requirements.txt"), encoding="utf-8") as fh:
            root_req = fh.read()
        for pkg in ("mcp>=", "httpx>=", "python-dotenv>=", "ezdxf>=", "quiddity>=", "crosscad-ir @"):
            self.assertIn(pkg, root_req)
        with open(os.path.join(repo_root, "adapters", "claude", "requirements.txt"), encoding="utf-8") as fh:
            adapter_req = fh.read()
        self.assertIn("-r ../../requirements.txt", adapter_req)

    def test_d2_and_d3_release_artifacts_and_stale_interop(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in cad_doctor.REQUIRED_RELEASE_FILES:
                with open(os.path.join(tmp, name), "wb") as fh:
                    fh.write(b"x" * 16)

            d2 = cad_doctor.check_release_artifacts(tmp)
            d3_clean = cad_doctor.check_stale_interop_dlls(tmp)
            self.assertEqual(d2.status, cad_doctor.STATUS_OK)
            self.assertEqual(d3_clean.status, cad_doctor.STATUS_OK)

            # Drop a stale SolidWorks.Interop.sldworks.dll -> D3 must FAIL.
            with open(os.path.join(tmp, "SolidWorks.Interop.sldworks.dll"), "wb") as fh:
                fh.write(b"stale")
            d3_stale = cad_doctor.check_stale_interop_dlls(tmp)
            self.assertEqual(d3_stale.status, cad_doctor.STATUS_FAIL)
            self.assertIn("SolidWorks.Interop.sldworks.dll", d3_stale.details["stale_dlls"])

    def test_d8_client_exe_override_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel_dir = os.path.join(tmp, "bin", "Release")
            dbg_dir = os.path.join(tmp, "bin", "Debug")
            os.makedirs(rel_dir, exist_ok=True)
            os.makedirs(dbg_dir, exist_ok=True)
            rel_exe = os.path.join(rel_dir, "MCP_Solidworks_Mechdog.exe")
            dbg_exe = os.path.join(dbg_dir, "MCP_Solidworks_Mechdog.exe")
            with open(rel_exe, "wb") as fh:
                fh.write(b"release")
            with open(dbg_exe, "wb") as fh:
                fh.write(b"debug")

            cfg_path = os.path.join(tmp, "mcp.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {"mcpServers": {"MCP_Solidworks_Mechdog": {"env": {"EXECUTION_EXE_PATH": dbg_exe}}}},
                    fh,
                )
            warn_res = cad_doctor.check_client_exe_overrides(rel_dir, config_paths=[("workbuddy", cfg_path)])
            self.assertEqual(warn_res.status, cad_doctor.STATUS_WARN)
            self.assertEqual(len(warn_res.details["mismatches"]), 1)

            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {"mcpServers": {"MCP_Solidworks_Mechdog": {"env": {"EXECUTION_EXE_PATH": rel_exe}}}},
                    fh,
                )
            ok_res = cad_doctor.check_client_exe_overrides(rel_dir, config_paths=[("workbuddy", cfg_path)])
            self.assertEqual(ok_res.status, cad_doctor.STATUS_OK)

    def test_d4_port_health_states(self):
        idle = cad_doctor.check_port_and_health(
            "http://localhost:5001",
            _probe_fn=lambda h, p, t: {"listening": False, "health": None, "error": None},
        )
        self.assertEqual(idle.status, cad_doctor.STATUS_WARN)

        healthy = cad_doctor.check_port_and_health(
            "http://localhost:5001",
            _probe_fn=lambda h, p, t: {
                "listening": True,
                "http_status": 200,
                "health": {"comAttached": True, "solidworksVersion": "32.4.0"},
                "error": None,
            },
        )
        self.assertEqual(healthy.status, cad_doctor.STATUS_OK)

        conflict = cad_doctor.check_port_and_health(
            "http://localhost:5001",
            _probe_fn=lambda h, p, t: {
                "listening": True,
                "http_status": 404,
                "health": None,
                "error": "HTTP 404",
            },
        )
        self.assertEqual(conflict.status, cad_doctor.STATUS_FAIL)

    def test_d6_d7_zombie_and_uac_mismatch(self):
        d6, d7 = cad_doctor.check_sldworks_processes_and_uac(
            _procs_fn=lambda: [
                {"pid": 1234, "hwnd": 0, "title": "", "access": "inaccessible_or_higher_uac"}
            ],
            _elevated_fn=lambda: False,
        )
        self.assertEqual(d6.status, cad_doctor.STATUS_WARN)
        self.assertIn("zombie", d6.summary.lower())
        self.assertEqual(d7.status, cad_doctor.STATUS_FAIL)
        self.assertIn("MK_E_UNAVAILABLE", d7.summary)


class RegisterMcpTests(unittest.TestCase):
    def test_default_discovery_is_search(self):
        entry = register_mcp.build_server_entry(repo_root=_REPO_ROOT, python_exe=r"C:\py\python.exe")
        self.assertEqual(entry["env"]["MECHDOG_MCP_DISCOVERY"], "search")
        self.assertTrue(entry["args"][0].endswith(os.path.join("adapters", "claude", "server.py")))

    def test_json_merge_preserves_other_servers_and_creates_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "mcp.json")
            original = {
                "mcpServers": {
                    "other_server": {"command": "node", "args": ["index.js"]},
                }
            }
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump(original, fh)

            entry = register_mcp.build_server_entry(
                repo_root=_REPO_ROOT, discovery="search", python_exe=r"C:\py\python.exe"
            )
            # Dry-run does not touch disk or create backup.
            dry = register_mcp.register_client("workbuddy", cfg, entry, dry_run=True)
            self.assertEqual(dry["action"], "added")
            self.assertIsNone(dry["backup"])
            with open(cfg, "r", encoding="utf-8") as fh:
                self.assertNotIn(register_mcp.SERVER_KEY, json.load(fh)["mcpServers"])

            # Real write creates .bak and preserves other_server.
            res = register_mcp.register_client(
                "workbuddy", cfg, entry, dry_run=False, timestamp="20261208-200000"
            )
            self.assertEqual(res["action"], "added")
            self.assertTrue(res["backup"] and os.path.isfile(res["backup"]))
            with open(cfg, "r", encoding="utf-8") as fh:
                merged = json.load(fh)
            self.assertIn("other_server", merged["mcpServers"])
            self.assertEqual(merged["mcpServers"][register_mcp.SERVER_KEY], entry)

            # Second run is idempotent -> unchanged, no new backup.
            res2 = register_mcp.register_client(
                "workbuddy", cfg, entry, dry_run=False, timestamp="20261208-200001"
            )
            self.assertEqual(res2["action"], "unchanged")
            self.assertIsNone(res2["backup"])

    def test_malformed_json_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "mcp.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("{ broken json")
            entry = register_mcp.build_server_entry(repo_root=_REPO_ROOT, python_exe=r"C:\py\python.exe")
            with self.assertRaises(ValueError):
                register_mcp.register_client("cursor", cfg, entry)

    def test_codex_toml_merge_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.toml")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write('[mcp_servers.other]\ncommand = "echo"\nargs = ["hi"]\n')
            entry = register_mcp.build_server_entry(
                repo_root=_REPO_ROOT, discovery="search", python_exe=r"C:\py\python.exe"
            )
            res = register_mcp.register_client("codex", cfg, entry, timestamp="20261208-200000")
            self.assertEqual(res["action"], "added")
            with open(cfg, "r", encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("[mcp_servers.other]", text)
            self.assertIn("[mcp_servers.MCP_Solidworks_Mechdog]", text)
            self.assertIn('MECHDOG_MCP_DISCOVERY = "search"', text)

            res2 = register_mcp.register_client("codex", cfg, entry, timestamp="20261208-200001")
            self.assertEqual(res2["action"], "unchanged")


if __name__ == "__main__":
    unittest.main()
