"""C-side receipt journal for SFTPGo local storage. Never expose the journal via SFTP."""

import hashlib
import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from .execution import Access
from .ledger import connect, now
from .organization import validate_id
from .planning import fingerprint


def directory(root, *parts):
    folder = root
    for part in parts:
        folder = folder / validate_id(part)
        if folder.resolve() != folder or folder.is_symlink():
            raise ValueError("共有先のリンクは禁止です")
    return folder


def copy_once(source, dest, digest, size):
    if (
        not stat.S_ISREG(source.lstat().st_mode)
        or source.is_symlink()
        or source.stat().st_size != size
        or source.resolve() != source
    ):
        raise ValueError("提出ファイル不一致")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
        path = Path(tmp.name)
        try:
            with source.open("rb") as stream:
                h = hashlib.sha256()
                remaining = size
                while chunk := stream.read(min(remaining + 1, 1048576)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("容量超過")
                    tmp.write(chunk)
                    h.update(chunk)
                if remaining or h.hexdigest() != digest:
                    raise ValueError("提出ハッシュ不一致")
            tmp.close()
            try:
                if os.name == "nt":
                    path.rename(dest)
                else:
                    os.link(path, dest)
            except FileExistsError:
                if dest.resolve() != dest or not dest.is_file():
                    raise ValueError("公開先不正") from None
                with dest.open("rb") as old:
                    if hashlib.file_digest(old, "sha256").hexdigest() != digest:
                        raise ValueError("同じ版の上書きは禁止です") from None
        finally:
            tmp.close()
            path.unlink(missing_ok=True)


class Exchange:
    def __init__(self, org, root, check):
        self.org = org
        self.root = Path(root).resolve(strict=True)
        self.check = check
        with connect(org) as db:
            db.db.execute(
                "CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, project TEXT,author TEXT,name TEXT,version TEXT,digest TEXT,size INTEGER,at TEXT, UNIQUE(project,author,name,version))"
            )
            db.db.execute(
                "CREATE TABLE IF NOT EXISTS copies(receipt TEXT REFERENCES receipts, reader TEXT, at TEXT, revoked TEXT, disposal TEXT, PRIMARY KEY(receipt,reader))"
            )

    def allow(self, actor, operation, scope):
        if self.check(actor, operation, scope) is not Access.ALLOW:
            raise PermissionError("共有権限がありません")

    def receive(self, project, author, name, version, digest, size):
        key = (project, author, name, version)
        self.allow(author, "submit", key)
        if type(size) != int or size < 0:
            raise ValueError("容量不正")
        rid = fingerprint([*key, digest, size])
        source = directory(self.root, "incoming", *key)
        dest = directory(self.root, "vault", rid)
        with connect(self.org) as db:
            if not db.db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
                raise ValueError("未登録案件")
            prior = db.db.execute(
                "SELECT id FROM receipts WHERE project=? AND author=? AND name=? AND version=?", key
            ).fetchone()
            if prior:
                if prior[0] != rid:
                    raise ValueError("同じ版の上書きは禁止です")
                return rid
        copy_once(source, dest, digest, size)
        with connect(self.org) as db:
            self.allow(author, "submit", key)
            db.db.execute(
                "INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?,?,?,?)",
                (rid, *key, digest, size, now()),
            )
            if not db.db.execute("SELECT 1 FROM receipts WHERE id=?", (rid,)).fetchone():
                raise ValueError("版競合")
        return rid

    def deliver(self, reader, rid):
        with connect(self.org) as db:
            row = db.db.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
            if not row:
                raise ValueError("未受領")
            self.allow(reader, "read", (row["project"], row["author"], row["name"], row["version"]))
            if db.db.execute(
                "SELECT 1 FROM copies WHERE receipt=? AND reader=? AND revoked IS NOT NULL",
                (rid, reader),
            ).fetchone():
                raise PermissionError("失効済み")
            dest = directory(self.root, "outgoing", row["project"], reader, rid)
            copy_once(directory(self.root, "vault", rid), dest, row["digest"], row["size"])
            db.db.execute(
                "INSERT OR IGNORE INTO copies VALUES(?,?,?,NULL,NULL)", (rid, reader, now())
            )
            return row["digest"]

    def revoke(self, reader, rid, evidence=None):
        with connect(self.org) as db:
            row = db.db.execute(
                "SELECT project FROM receipts JOIN copies ON id=receipt WHERE id=? AND reader=?",
                (rid, reader),
            ).fetchone()
            if not row:
                raise ValueError("未配信")
            directory(self.root, "outgoing", row["project"], reader, rid).unlink(missing_ok=True)
            db.db.execute(
                "UPDATE copies SET revoked=coalesce(revoked,?),disposal=coalesce(disposal,?) WHERE receipt=? AND reader=?",
                (now(), evidence, rid, reader),
            )


class SftpClient:
    """Run on an assigned workstation with its own SSH identity and known_hosts."""

    def __init__(self, address, user, port):
        import ipaddress

        self.address = str(ipaddress.IPv4Address(address))
        self.user = validate_id(user)
        if type(port) != int or not 1 <= port <= 65535:
            raise ValueError("port")
        self.port = port

    def _batch(self, folder, line):
        import subprocess

        subprocess.run(
            [
                "sftp",
                "-F",
                "none",
                "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes",
                "-oForwardAgent=no",
                "-P",
                str(self.port),
                "-b",
                "-",
                self.user + "@" + self.address,
            ],
            input=(line + "\n").encode(),
            cwd=folder,
            timeout=600,
            check=True,
            capture_output=True,
        )

    def submit(self, path, name, version):
        from tempfile import TemporaryDirectory

        path = Path(path).resolve(strict=True)
        with path.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        size = path.stat().st_size
        with TemporaryDirectory() as folder:
            copy_once(path, Path(folder) / "upload", digest, size)
            self._batch(folder, f"put upload /submit/{validate_id(name)}/{validate_id(version)}")
        return digest, size

    def fetch(self, rid, digest, size, destination):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            self._batch(folder, f"get /read/{validate_id(rid)} download")
            copy_once(
                Path(folder).resolve() / "download", Path(destination).absolute(), digest, size
            )
