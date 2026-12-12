import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "smoke"))

import test_jupyter_server_api  # noqa: E402 - loaded from tests/smoke, not an installed package


class FakeWebSocket:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.sent = []
        self.timeouts = []
        self.closed = False

    def send(self, payload):
        self.sent.append(payload)

    def recv(self):
        return json.dumps(next(self.messages))

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def close(self):
        self.closed = True


def message(channel, msg_type, parent="request-1", content=None):
    return {
        "channel": channel,
        "header": {"msg_type": msg_type},
        "parent_header": {"msg_id": parent},
        "content": content or {},
    }


class JupyterServerApiTests(unittest.TestCase):
    def test_websocket_execution_filters_by_request_and_waits_for_completion(self):
        request = test_jupyter_server_api.make_execute_request(
            session_id="session-1",
            msg_id="request-1",
            code="6 * 7",
        )
        ws = FakeWebSocket([
            message("iopub", "status", parent="startup", content={"execution_state": "idle"}),
            message("shell", "execute_reply", content={"status": "ok"}),
            message("iopub", "execute_result", content={"data": {"text/plain": "42"}}),
            message("iopub", "status", content={"execution_state": "idle"}),
        ])

        test_jupyter_server_api.execute_over_websocket(ws, request)

        sent = json.loads(ws.sent[0])
        self.assertEqual(sent["header"]["msg_id"], "request-1")
        self.assertEqual(sent["header"]["session"], "session-1")
        self.assertEqual(sent["header"]["msg_type"], "execute_request")
        self.assertEqual(sent["channel"], "shell")
        self.assertEqual(sent["content"]["code"], "6 * 7")
        self.assertFalse(sent["content"]["store_history"])
        self.assertTrue(ws.timeouts)

    def test_channels_connection_uses_token_and_same_origin(self):
        ws = FakeWebSocket([])
        websocket_module = types.SimpleNamespace(create_connection=mock.Mock(return_value=ws))
        with mock.patch.dict(sys.modules, {"websocket": websocket_module}):
            connected = test_jupyter_server_api.connect_channels(
                "http://127.0.0.1:8889",
                kernel_id="kernel-1",
                session_id="session-1",
                token="dummy",
            )

        self.assertIs(connected, ws)
        args, kwargs = websocket_module.create_connection.call_args
        self.assertEqual(
            args[0],
            "ws://127.0.0.1:8889/api/kernels/kernel-1/channels?session_id=session-1",
        )
        self.assertEqual(kwargs["header"], ["Authorization: token dummy"])
        self.assertEqual(kwargs["origin"], "http://127.0.0.1:8889")
        self.assertEqual(kwargs["timeout"], 10)


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class JupyterRestApiTests(unittest.TestCase):
    def test_create_kernel_request_uses_token_and_json(self):
        response = FakeResponse(201, b'{"id":"kernel-1","name":"python3"}')
        with mock.patch("test_jupyter_server_api.urllib.request.urlopen", return_value=response) as request:
            status, payload = test_jupyter_server_api.api_request(
                "POST",
                "http://127.0.0.1:8889/api/kernels",
                token="dummy",
                payload={"name": "python3"},
            )

        self.assertEqual(status, 201)
        self.assertEqual(payload["id"], "kernel-1")
        http_request = request.call_args.args[0]
        self.assertEqual(http_request.method, "POST")
        self.assertEqual(http_request.get_header("Authorization"), "token dummy")
        self.assertEqual(json.loads(http_request.data), {"name": "python3"})


class ExitedProcess:
    def poll(self):
        return 1


class ServerStartupTests(unittest.TestCase):
    def test_early_process_exit_includes_jupyter_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "jupyter.log"
            log.write_text("startup failed: invalid configuration\n", encoding="utf-8")
            with mock.patch(
                "test_jupyter_server_api.api_request",
                side_effect=RuntimeError("not ready"),
            ), self.assertRaisesRegex(RuntimeError, "invalid configuration"):
                test_jupyter_server_api.wait_for_server(
                    ExitedProcess(),
                    "http://127.0.0.1:8889",
                    token="dummy",
                    log_path=log,
                    timeout=1,
                )


class HangingProcess:
    def __init__(self):
        self.terminated = False
        self.killed = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout):
        if not self.killed:
            raise subprocess.TimeoutExpired("jupyter", timeout)
        return 0

    def kill(self):
        self.killed = True


class ServerCleanupTests(unittest.TestCase):
    def test_cleanup_kills_process_after_terminate_timeout(self):
        process = HangingProcess()

        test_jupyter_server_api.terminate_process(process)

        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)


class RunningProcess:
    def poll(self):
        return None


class ServerLifecycleTests(unittest.TestCase):
    def test_rest_and_websocket_lifecycle_closes_kernel_and_server(self):
        process = RunningProcess()
        request = test_jupyter_server_api.make_execute_request(
            session_id="session-1",
            msg_id="request-1",
            code="6 * 7",
        )
        ws = FakeWebSocket([
            message("shell", "execute_reply", content={"status": "ok"}),
            message("iopub", "execute_result", content={"data": {"text/plain": "42"}}),
            message("iopub", "status", content={"execution_state": "idle"}),
        ])
        api_calls = [
            (201, {"id": "kernel-1", "name": "python3"}),
            (200, {"id": "kernel-1", "name": "python3"}),
            (204, None),
        ]
        with mock.patch("test_jupyter_server_api.find_free_port", return_value=8889), mock.patch(
            "test_jupyter_server_api.secrets.token_hex", return_value="dummy"
        ), mock.patch("test_jupyter_server_api.subprocess.Popen", return_value=process) as popen, mock.patch(
            "test_jupyter_server_api.wait_for_server"
        ), mock.patch(
            "test_jupyter_server_api.api_request", side_effect=api_calls
        ) as api_request, mock.patch(
            "test_jupyter_server_api.connect_channels", return_value=ws
        ), mock.patch(
            "test_jupyter_server_api.make_execute_request", return_value=request
        ), mock.patch("test_jupyter_server_api.terminate_process") as terminate:
            test_jupyter_server_api.main()

        command = popen.call_args.args[0]
        self.assertIn("--IdentityProvider.token=dummy", command)
        self.assertIn("--ServerApp.port_retries=0", command)
        self.assertEqual(
            [call.args[0] for call in api_request.call_args_list],
            ["POST", "GET", "DELETE"],
        )
        self.assertTrue(ws.closed)
        terminate.assert_called_once_with(process)

    def test_port_collision_retries_with_a_fresh_port(self):
        with mock.patch(
            "test_jupyter_server_api.find_free_port",
            side_effect=[8889, 8890],
        ), mock.patch(
            "test_jupyter_server_api._run_server_attempt",
            side_effect=[
                test_jupyter_server_api.PortCollisionError("address already in use"),
                None,
            ],
        ) as attempt:
            test_jupyter_server_api.main()

        self.assertEqual(attempt.call_count, 2)
        self.assertEqual(attempt.call_args_list[1].kwargs["port"], 8890)

    def test_primary_execution_error_survives_cleanup_delete_failure(self):
        process = RunningProcess()
        ws = FakeWebSocket([])
        with mock.patch("test_jupyter_server_api.find_free_port", return_value=8889), mock.patch(
            "test_jupyter_server_api.secrets.token_hex", return_value="dummy"
        ), mock.patch("test_jupyter_server_api.subprocess.Popen", return_value=process), mock.patch(
            "test_jupyter_server_api.wait_for_server"
        ), mock.patch(
            "test_jupyter_server_api.api_request",
            side_effect=[
                (201, {"id": "kernel-1", "name": "python3"}),
                RuntimeError("delete failed"),
            ],
        ), mock.patch(
            "test_jupyter_server_api.connect_channels", return_value=ws
        ), mock.patch(
            "test_jupyter_server_api.execute_over_websocket",
            side_effect=AssertionError("execution failed"),
        ), mock.patch("test_jupyter_server_api.terminate_process") as terminate, self.assertRaisesRegex(
            AssertionError, "execution failed"
        ):
            test_jupyter_server_api.main()

        self.assertTrue(ws.closed)
        terminate.assert_called_once_with(process)


if __name__ == "__main__":
    unittest.main()
