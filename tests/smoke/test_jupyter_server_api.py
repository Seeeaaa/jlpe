"""Exercise Jupyter Server REST and WebSocket APIs without external network."""

import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


def _read_log(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-8000:]
    except OSError:
        return "<Jupyter log unavailable>"


def terminate_process(process) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def wait_for_server(process, base_url: str, *, token: str, log_path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        exit_code = process.poll()
        if exit_code is not None:
            raise RuntimeError(
                f"Jupyter Server exited with code {exit_code} before readiness:\n{_read_log(log_path)}"
            )
        try:
            status, _ = api_request("GET", f"{base_url}/api/status", token=token)
            if status == 200:
                return
        except RuntimeError:
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Jupyter Server did not become ready:\n{_read_log(log_path)}")
        time.sleep(0.25)


def api_request(method: str, url: str, *, token: str, payload: dict | None = None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Accept": "application/json",
            "Authorization": f"token {token}",
            "Content-Type": "application/json",
            "User-Agent": "jlpe-jupyter-server-smoke",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        raw = error.read()
        error.close()
        detail = raw.decode("utf-8", errors="replace") or str(error)
        raise RuntimeError(f"Jupyter API HTTP {error.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as error:
        detail = getattr(error, "reason", None) or str(error) or error.__class__.__name__
        raise RuntimeError(f"Jupyter API transport error: {detail}") from None
    return status, json.loads(raw) if raw else None


def connect_channels(base_url: str, *, kernel_id: str, session_id: str, token: str):
    # websocket-client is present in the image; keeping the import lazy lets
    # the CI helper tests exercise protocol logic on a minimal Python runner.
    import websocket

    kernel = urllib.parse.quote(kernel_id, safe="")
    session = urllib.parse.quote(session_id, safe="")
    ws_url = base_url.replace("http://", "ws://", 1)
    return websocket.create_connection(
        f"{ws_url}/api/kernels/{kernel}/channels?session_id={session}",
        header=[f"Authorization: token {token}"],
        origin=base_url,
        timeout=10,
    )


def make_execute_request(*, session_id: str, msg_id: str, code: str) -> dict:
    return {
        "header": {
            "msg_id": msg_id,
            "username": "jlpe-smoke",
            "session": session_id,
            "msg_type": "execute_request",
            "version": "5.3",
        },
        "parent_header": {},
        "metadata": {},
        "content": {
            "code": code,
            "silent": False,
            "store_history": False,
            "user_expressions": {},
            "allow_stdin": False,
            "stop_on_error": True,
        },
        "channel": "shell",
        "buffers": [],
    }


def _message_type(message: dict) -> str:
    return message.get("msg_type") or message["header"]["msg_type"]


def execute_over_websocket(ws, request: dict, *, timeout: float = 60) -> None:
    """Execute one request and require its reply, result, and idle status."""
    msg_id = request["header"]["msg_id"]
    ws.send(json.dumps(request))
    deadline = time.monotonic() + timeout
    reply_seen = False
    result_seen = False
    idle_seen = False
    while not (reply_seen and result_seen and idle_seen):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out waiting for Jupyter WebSocket execution")
        ws.settimeout(remaining)
        message = json.loads(ws.recv())
        if message.get("parent_header", {}).get("msg_id") != msg_id:
            continue
        channel = message.get("channel")
        message_type = _message_type(message)
        if channel == "shell" and message_type == "execute_reply":
            assert message["content"]["status"] == "ok", message["content"]
            reply_seen = True
        elif channel == "iopub" and message_type == "execute_result":
            assert message["content"]["data"]["text/plain"] == "42", message["content"]
            result_seen = True
        elif channel == "iopub" and message_type == "error":
            raise AssertionError(f"kernel execution error: {message['content']}")
        elif (
            channel == "iopub"
            and message_type == "status"
            and message["content"].get("execution_state") == "idle"
        ):
            idle_seen = True


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class PortCollisionError(RuntimeError):
    """Jupyter failed to bind its explicitly requested loopback port."""


def _run_server_attempt(*, port: int, token: str, session_id: str, msg_id: str, work_dir: Path, env: dict, log_path: Path) -> None:
    base_url = f"http://127.0.0.1:{port}"
    command = [
        sys.executable,
        "-m",
        "jupyterlab",
        "--allow-root",
        "--no-browser",
        "--ip=127.0.0.1",
        f"--port={port}",
        "--ServerApp.port_retries=0",
        f"--IdentityProvider.token={token}",
        "--ServerApp.disable_check_xsrf=False",
        f"--ServerApp.root_dir={work_dir}",
    ]
    process = None
    ws = None
    kernel_id = None
    try:
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env)
        try:
            wait_for_server(process, base_url, token=token, log_path=log_path, timeout=60)
        except RuntimeError as error:
            detail = str(error).lower()
            if "address already in use" in detail or "errno 98" in detail:
                raise PortCollisionError(str(error)) from error
            raise

        status, kernel = api_request(
            "POST",
            f"{base_url}/api/kernels",
            token=token,
            payload={"name": "python3"},
        )
        assert status == 201, f"kernel creation returned HTTP {status}: {kernel}"
        kernel_id = kernel["id"]
        ws = connect_channels(base_url, kernel_id=kernel_id, session_id=session_id, token=token)
        execute_over_websocket(
            ws,
            make_execute_request(session_id=session_id, msg_id=msg_id, code="6 * 7"),
        )

        status, model = api_request(
            "GET",
            f"{base_url}/api/kernels/{urllib.parse.quote(kernel_id, safe='')}",
            token=token,
        )
        assert status == 200 and model["id"] == kernel_id and model["name"] == "python3", model
        status, _ = api_request(
            "DELETE",
            f"{base_url}/api/kernels/{urllib.parse.quote(kernel_id, safe='')}",
            token=token,
        )
        assert status == 204, f"kernel deletion returned HTTP {status}"
        kernel_id = None
        print("jupyter server api: OK (REST kernel lifecycle + WebSocket execute_reply + execute_result)")
    except PortCollisionError:
        raise
    except Exception:
        print(f"--- Jupyter Server log ---\n{_read_log(log_path)}", file=sys.stderr)
        raise
    finally:
        primary_error = sys.exc_info()[0]
        try:
            try:
                if ws is not None:
                    ws.close()
            except Exception as cleanup_error:
                if primary_error is None:
                    raise
                print(f"warning: WebSocket cleanup failed: {cleanup_error}", file=sys.stderr)
        finally:
            try:
                try:
                    if kernel_id is not None:
                        api_request(
                            "DELETE",
                            f"{base_url}/api/kernels/{urllib.parse.quote(kernel_id, safe='')}",
                            token=token,
                        )
                except Exception as cleanup_error:
                    if primary_error is None:
                        raise
                    print(f"warning: kernel cleanup failed: {cleanup_error}", file=sys.stderr)
            finally:
                try:
                    if process is not None:
                        terminate_process(process)
                except Exception as cleanup_error:
                    if primary_error is None:
                        raise
                    print(f"warning: server cleanup failed: {cleanup_error}", file=sys.stderr)


def main() -> None:
    token = secrets.token_hex(16)
    session_id = uuid.uuid4().hex
    msg_id = uuid.uuid4().hex

    with tempfile.TemporaryDirectory(prefix="jlpe-jupyter-server-") as tmp:
        root = Path(tmp)
        work_dir = root / "work"
        work_dir.mkdir()
        for name in ("config", "data", "runtime"):
            (root / name).mkdir()
        env = os.environ.copy()
        env.update(
            JUPYTER_CONFIG_DIR=str(root / "config"),
            JUPYTER_DATA_DIR=str(root / "data"),
            JUPYTER_RUNTIME_DIR=str(root / "runtime"),
        )
        for attempt in range(3):
            port = find_free_port()
            try:
                _run_server_attempt(
                    port=port,
                    token=token,
                    session_id=session_id,
                    msg_id=msg_id,
                    work_dir=work_dir,
                    env=env,
                    log_path=root / f"jupyter-{attempt + 1}.log",
                )
                return
            except PortCollisionError as error:
                if attempt == 2:
                    raise
                print(f"Jupyter port collision on {port}; retrying with a fresh port: {error}")


if __name__ == "__main__":
    main()
