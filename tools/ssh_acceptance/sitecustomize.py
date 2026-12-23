"""Isolated Electron acceptance only. Resolve a reserved test name to the owned SSH appliance."""
import json
import os
from pathlib import Path

fixture = os.getenv("MODOT_TEST_SSH_FIXTURE")
if fixture:
    from loop import repository_import, repository_ssh

    box = Path(fixture).resolve(strict=True)
    original = repository_import.public_addresses
    argv_for_host = repository_ssh._ssh_argv

    def resolve(host, check):
        if host != "fixture.example":
            return original(host, check)
        check()
        return "127.0.0.1"

    def args(destination, address):
        argv = argv_for_host(destination, address)
        if destination.host != "fixture.example" or address != "127.0.0.1":
            return argv
        # Prevent consulting any real identity, agent or known_hosts on this test machine.
        return [argv[0], "-oIdentityAgent=none", "-oIdentityFile=none", "-oGlobalKnownHostsFile=none",
                "-oUserKnownHostsFile=" + str(box / "hosts"), *argv[1:]]

    repository_import.public_addresses = resolve
    repository_ssh._ssh_argv = args
