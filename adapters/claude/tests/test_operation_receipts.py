"""Offline unit tests for Commit 2: operation receipts, timeout polling, HTTP 409 recovery, and get_operation_status."""
from __future__ import annotations

import json
import os
import sys
import unittest
import uuid
from unittest.mock import patch

import httpx

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import execution_client as ec  # noqa: E402
import server  # noqa: E402


class _FakeHttpResponse:
    def __init__(self, status_code: int, body=None, text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text or (json.dumps(body) if body is not None else "")

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("GET", "http://localhost:5001/test")
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)


class _ScriptedClient:
    def __init__(self, post_outcomes=None, get_outcomes=None):
        self.post_outcomes = list(post_outcomes or [])
        self.get_outcomes = list(get_outcomes or [])
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None):
        self.calls.append(("POST", url, json))
        outcome = self.post_outcomes.pop(0) if len(self.post_outcomes) > 1 else self.post_outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get(self, url):
        self.calls.append(("GET", url, None))
        outcome = self.get_outcomes.pop(0) if len(self.get_outcomes) > 1 else self.get_outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TestOperationReceipts(unittest.TestCase):
    def test_timeout_polls_running_then_returns_completed_receipt(self):
        op_id = str(uuid.uuid4())
        done_body = {
            "status": "COMPLETED",
            "operationId": op_id,
            "stateVersion": 12,
            "server_instance": "srv-1",
            "cadState": {"features": ["圆角54"]},
        }
        client = _ScriptedClient(
            post_outcomes=[httpx.ReadTimeout("timed out")],
            get_outcomes=[
                _FakeHttpResponse(200, {"status": "RUNNING", "operationId": op_id, "server_instance": "srv-1"}),
                _FakeHttpResponse(200, done_body),
            ],
        )
        with patch.object(ec, "_http_client", return_value=client), \
             patch.object(ec, "RECEIPT_POLL_INTERVAL", 0.0), \
             patch.object(ec, "RECEIPT_WAIT_TIMEOUT", 5.0):
            resp = ec.call_tool("add_edge_feature", op_id, 11, {"radius": 0.01})
        self.assertEqual(resp, done_body)
        get_urls = [u for m, u, _ in client.calls if m == "GET"]
        self.assertEqual(len(get_urls), 2)
        self.assertTrue(get_urls[0].endswith("/operations/" + op_id))

    def test_timeout_returns_failed_receipt_unchanged(self):
        op_id = str(uuid.uuid4())
        fail_body = {
            "status": "FAILED",
            "operationId": op_id,
            "stateVersion": 11,
            "error": {"code": "FEATURE_CREATION_FAILED", "message": "fillet returned null"},
        }
        client = _ScriptedClient(
            post_outcomes=[httpx.ReadTimeout("timed out")],
            get_outcomes=[_FakeHttpResponse(200, fail_body)],
        )
        with patch.object(ec, "_http_client", return_value=client), \
             patch.object(ec, "RECEIPT_POLL_INTERVAL", 0.0):
            resp = ec.call_tool("add_edge_feature", op_id, 11, {"radius": 0.01})
        self.assertEqual(resp["status"], "FAILED")
        self.assertEqual(resp["error"]["code"], "FEATURE_CREATION_FAILED")

    def test_disconnect_with_unknown_receipt_raises_unconfirmed(self):
        op_id = str(uuid.uuid4())
        client = _ScriptedClient(
            post_outcomes=[httpx.RemoteProtocolError("connection dropped")],
            get_outcomes=[_FakeHttpResponse(404, {"status": "UNKNOWN", "server_instance": "srv-2"})],
        )
        with patch.object(ec, "_http_client", return_value=client), \
             patch.object(ec, "RECEIPT_POLL_INTERVAL", 0.0):
            with self.assertRaises(ec.UnconfirmedOperationError) as ctx:
                ec.call_tool("add_edge_feature", op_id, 11, {"radius": 0.01})
        exc = ctx.exception
        self.assertEqual(exc.operation_id, op_id)
        self.assertEqual(exc.tool_name, "add_edge_feature")
        self.assertEqual(exc.receipt_status, "UNKNOWN")
        self.assertEqual(exc.server_instance, "srv-2")
        self.assertIn(f"operation_id={op_id}", str(exc))
        self.assertIn("status=UNKNOWN", str(exc))

    def test_http_409_conflict_recovers_running_and_completed(self):
        op_id = str(uuid.uuid4())
        done_body = {"status": "COMPLETED", "operationId": op_id, "stateVersion": 20, "server_instance": "srv-1"}

        # Case A: 409 carries COMPLETED directly
        c1 = _ScriptedClient(post_outcomes=[_FakeHttpResponse(409, done_body)])
        with patch.object(ec, "_http_client", return_value=c1):
            r1 = ec.call_tool("extrude_feature", op_id, 19, {"depth": 0.01})
        self.assertEqual(r1, done_body)

        # Case B: 409 carries RUNNING -> poll -> COMPLETED
        c2 = _ScriptedClient(
            post_outcomes=[_FakeHttpResponse(409, {"status": "RUNNING", "operationId": op_id})],
            get_outcomes=[_FakeHttpResponse(200, done_body)],
        )
        with patch.object(ec, "_http_client", return_value=c2), \
             patch.object(ec, "RECEIPT_POLL_INTERVAL", 0.0):
            r2 = ec.call_tool("extrude_feature", op_id, 19, {"depth": 0.01})
        self.assertEqual(r2, done_body)

    def test_get_operation_status_tool_valid_and_invalid_uuid(self):
        op_id = str(uuid.uuid4())
        client = _ScriptedClient(
            get_outcomes=[_FakeHttpResponse(200, {"status": "COMPLETED", "operationId": op_id})]
        )
        with patch.object(ec, "_http_client", return_value=client):
            ok = json.loads(server.get_operation_status(op_id))
        self.assertEqual(ok["status"], "COMPLETED")

        bad = json.loads(server.get_operation_status("not-a-uuid"))
        self.assertEqual(bad["status"], "INVALID_ID")
        self.assertEqual(bad["operationId"], "not-a-uuid")

    def test_get_state_info_preserves_server_instance(self):
        client = _ScriptedClient(
            get_outcomes=[_FakeHttpResponse(200, {"stateVersion": 77, "server_instance": "abc-123"})]
        )
        with patch.object(ec, "_http_client", return_value=client):
            info = ec.get_state_info()
            sv = ec.get_state()
        self.assertEqual(info, {"stateVersion": 77, "server_instance": "abc-123"})
        self.assertEqual(sv, 77)


if __name__ == "__main__":
    unittest.main()
