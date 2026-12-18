"""Run only against an isolated SFTPGo fixture with a disposable shared root."""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agokit.exchange import SftpClient


def denied(operation):
    try:
        operation()
    except subprocess.CalledProcessError:
        return
    raise AssertionError("unexpected access")


def run(root):
    writer = SftpClient("127.0.0.1", "writer", 42320)
    reader = SftpClient("127.0.0.1", "reader", 42321)
    name = uuid4().hex
    with TemporaryDirectory() as temp:
        p = Path(temp) / "sample"
        p.write_text("SSH試験", encoding="utf8")
        digest, size = writer.submit(p, "sample", name)
        with (root / "read" / name).open("xb") as out:
            out.write((root / "submit" / "sample" / name).read_bytes())
        dest = Path(temp) / "copy"
        reader.fetch(name, digest, size, dest)
        if dest.read_bytes() != p.read_bytes():
            raise AssertionError("download")
        denied(lambda: writer.submit(p, "sample", name))
        denied(lambda: reader.submit(p, "sample", name + "x"))
        denied(lambda: writer.fetch(name, digest, size, Path(temp) / "denied"))
        reader.fetch(name, digest, size, dest)
        writer.submit(p, "sample", name + "ok")
        print("SFTPGo round trip and denial checks passed")


if __name__ == "__main__":
    run(Path(sys.argv[1]))
