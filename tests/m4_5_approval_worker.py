"""Run a local, human-only permission request. No model or tool is invoked."""

from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import permissions, tools, workbench


def main(session_id):
    owner = tools.set_call({"sessionId": session_id, "runId": uuid.uuid4().hex})
    try:
        try:
            permissions.authorize({"kind": "host-shell", "argv": ["echo", "example"]}, human_only=True)
        except workbench.Problem as error:
            if error.code != "approval_denied":
                raise
            print("denied")
        else:
            print("allowed")
    finally:
        tools.reset_call(owner)


if __name__ == "__main__":
    main(sys.argv[1])
