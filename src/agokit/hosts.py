"""Direct LAN profiles. Never pass the user's SSH configuration to the running client."""

import ipaddress
import re
import shlex
import subprocess
from pathlib import PurePosixPath

from .organization import validate_id

NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
OPTIONS = (
    "BatchMode=yes",
    "PreferredAuthentications=publickey",
    "PubkeyAuthentication=yes",
    "PasswordAuthentication=no",
    "KbdInteractiveAuthentication=no",
    "StrictHostKeyChecking=yes",
    "ForwardAgent=no",
    "ForwardX11=no",
    "ClearAllForwardings=yes",
    "PermitLocalCommand=no",
    "ControlMaster=no",
    "ControlPath=none",
    "RequestTTY=no",
)


def profile(org, host):
    from .deployment import definition

    if not (org.root / "hosts" / f"{validate_id(host)}.yaml").is_file():
        raise ValueError("local または管理 PC に登録したホストを指定してください。")
    data = definition(org, "hosts", host, {"alias", "address", "network", "user", "port", "root"})
    validate_id(data["alias"])
    validate_id(data["user"])
    net = ipaddress.IPv4Network(data["network"])
    ip = ipaddress.IPv4Address(data["address"])
    root = PurePosixPath(data["root"])
    if (
        not any(net.subnet_of(n) for n in NETWORKS)
        or ip not in net
        or not root.is_absolute()
        or ".." in root.parts
        or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(root))
        or type(data["port"]) is not int
        or not 1 <= data["port"] <= 65535
    ):
        raise ValueError("LAN、接続先、作業場所を確認してください。")
    return data


def inspect(data):
    try:
        output = subprocess.run(
            ["ssh", "-G", data["alias"]], capture_output=True, text=True, check=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("SSH の実効設定を確認できません。") from exc
    fields = {}
    for line in output.splitlines():
        key, _, value = line.partition(" ")
        fields.setdefault(key.lower(), []).append(value.strip())
    expected = {"hostname": data["address"], "user": data["user"], "port": str(data["port"])}
    if any(fields.get(k) != [v] for k, v in expected.items()) or any(
        value.lower() not in ("no", "none", "false")
        for key in (
            "proxyjump",
            "proxycommand",
            "forwardagent",
            "forwardx11",
            "localforward",
            "remoteforward",
            "dynamicforward",
            "localcommand",
            "remotecommand",
            "hostkeyalias",
            "permitlocalcommand",
            "tunnel",
        )
        for value in fields.get(key, ())
    ):
        raise ValueError("SSH 別名の接続先または転送設定が許可範囲外です。")


def launch(data, command, project):
    inspect(data)
    cwd = str(PurePosixPath(data["root"]) / validate_id(project, project=True))
    options = [arg for setting in OPTIONS for arg in ("-o", setting)]
    remote = f"cd {shlex.quote(cwd)} && exec {shlex.join(command)}"
    return [
        "ssh",
        "-F",
        "none",
        "-T",
        *options,
        "-l",
        data["user"],
        "-p",
        str(data["port"]),
        data["address"],
        remote,
    ], cwd
