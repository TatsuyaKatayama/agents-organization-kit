"""Isolated SSH smoke test. Pass profile and runtime argv as a local JSON file."""

import json
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from agokit.bootstrap import Bootstrap, Requirement, ScriptDriver
from agokit.delivery import standby
from agokit.organization import Organization, initialize
from agokit.setup import SetupService
from examples.add_echo import add_echo


def run(folder, profile, command, sharing_test, prompt=False):
    root = Path(folder) / "lab"
    initialize(root)
    add_echo(root)

    def write(name, data):
        (root / name).write_text(yaml.safe_dump(data), encoding="utf8")

    write("hosts/lab.yaml", profile)
    write("runtimes/echo.yaml", {"protocol": "acp", "transport": "stdio", "command": command})
    write(
        "deployments/checker-local.yaml",
        {
            "agent": "checker",
            "host": "lab",
            "runtime": "echo",
            "delivery": True,
            "tools": ["python-version"],
        },
    )
    org = Organization.load(root)
    key = SetupService(org).plan()["candidate"]
    check = b"command -v sftp >/dev/null && echo ok || echo hold"
    pin = ScriptDriver.pin(check)
    driver = ScriptDriver(
        {pin: (check, b"")},
        isolated=lambda *_: False,
        sharing=lambda targets: (
            subprocess.run(sharing_test, timeout=60, check=True).returncode == 0
        ),
        restored=lambda: False,
        environment=lambda t, out: out.startswith("Linux"),
        checkpoint=lambda *_: False,
        rollback=lambda *_: False,
    )
    name = "checker-local"
    parent = Bootstrap(
        org,
        key,
        "test",
        "lab",
        {name: "target"},
        [Requirement("common", name, "sftp", "system", "available", "0", pin)],
        driver,
        datetime.now(UTC) + timedelta(minutes=5),
    )
    if prompt:
        from agokit import delivery

        delivery.distribute(org, name, key, True)
        trial = SetupService(org).test(key, name, "prompt", "ssh-live")
        print("prompt", trial["state"], flush=True)
        if not trial["ok"]:
            raise ValueError("ACP prompt failed")
    parent.run(parent.digest)
    result = standby(Organization.load(root), name)
    if not result["ok"]:
        raise ValueError(result)
    print("SSH + ACP + delivery + standby", result["state"], flush=True)


if __name__ == "__main__":
    spec = json.loads(Path(sys.argv[1]).read_text())
    with tempfile.TemporaryDirectory() as folder:
        run(folder, **spec)
