"""Run from a source checkout with python sdk/examples/python_host.py."""

from contextlib import closing
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk/python"))
from modot_sdk import HeadlessServer


def main():
    with tempfile.TemporaryDirectory() as data, HeadlessServer(data, server=ROOT / "bin/server.py") as host:
        client = host.client
        service = client.register_mcp({
            "id": "sample", "transport": "stdio", "command": sys.executable, "allowWrite": False,
            "args": ["-B", str(ROOT / "sdk/examples/local_mcp.py")],
        })
        catalog = client.request("POST", "/api/v2/plugins/host:sample/tools", {"server": service["server"]})
        print("MCP tool", catalog["tools"][0]["spec"]["name"])
        thread = client.create_conversation("Local example")
        client.set_host_context(thread["id"], {"selection": "Example selection"})
        with closing(client.events(session_id=thread["id"], last_event_id=0)) as events:
            print("SSE", next(events)["type"])
        # A fresh directory has no matching schedule, so this does not start a model run.
        receipt = client.trigger_event("sample.changed", eventId="sample-one")
        print("Scheduled runs", len(receipt["dispatched"]))
    print("Server exited", host.process.returncode)


if __name__ == "__main__":
    main()
