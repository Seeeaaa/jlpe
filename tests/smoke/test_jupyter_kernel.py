"""Smoke test for executing code in a real Jupyter kernel.

JupyterLab's HTTP endpoint and a kernelspec entry do not prove that ipykernel
can start and execute code. This probe starts the actual python3 kernel over
local ZeroMQ channels, checks the execute reply and result, and always cleans
up the kernel. No external network or filesystem access is used.
"""

import time

from jupyter_client import KernelManager


def main() -> None:
    manager = KernelManager(kernel_name="python3")
    client = None
    try:
        manager.start_kernel()
        client = manager.client()
        client.start_channels()
        client.wait_for_ready(timeout=30)

        msg_id = client.execute("6 * 7", store_history=False)
        # Startup traffic can leave an unrelated shell reply ahead of ours.
        # Match execute_reply by request id instead of assuming queue order.
        # The deadline covers the whole filtered wait, not each individual read.
        deadline = time.monotonic() + 30
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for matching execute_reply")
            reply = client.get_shell_msg(timeout=remaining)
            if reply["parent_header"].get("msg_id") == msg_id:
                break
        assert reply["content"]["status"] == "ok", f"execute_reply failed: {reply['content']}"

        result_seen = False
        while True:
            message = client.get_iopub_msg(timeout=30)
            if message["parent_header"].get("msg_id") != msg_id:
                continue
            message_type = message["msg_type"]
            if message_type == "execute_result":
                assert message["content"]["data"]["text/plain"] == "42", message["content"]
                result_seen = True
            elif message_type == "error":
                raise AssertionError("kernel execution error: %s" % (message["content"],))
            elif message_type == "status" and message["content"]["execution_state"] == "idle":
                break

        assert result_seen, "kernel became idle without an execute_result"
        print("jupyter kernel: OK (python3 execute_reply + execute_result)")
    finally:
        # Terminate the kernel before closing its channels, otherwise it can
        # fail while sending the final reply over an already closed socket.
        # Channels must still be stopped even if kernel shutdown itself fails.
        try:
            if manager.is_alive():
                manager.shutdown_kernel(now=False)
        finally:
            if client is not None:
                client.stop_channels()


if __name__ == "__main__":
    main()
