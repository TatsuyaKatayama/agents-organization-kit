"""Read only named workspace outputs. Also runs standalone on an SSH host."""

import codecs
import hashlib
import json
import os
import stat
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath


def valid_path(name):
    if not isinstance(name, str) or name.strip() != name or not name:
        return False
    path = PurePosixPath(name)
    return bool(
        path.parts
        and not path.is_absolute()
        and str(path) == name
        and ":" not in name
        and "\\" not in name
        and all(c.isprintable() or c == "　" for c in name)
        and all(
            part.casefold() not in ("..", ".agokit-roles", ".agokit", ".git")
            and not part.endswith((" ", "."))
            and not PureWindowsPath(part).is_reserved()
            for part in path.parts
        )
    )


def inspect_file(root, name, count_text):
    if not valid_path(name):
        return {"state": "invalid"}
    source = root
    try:
        for part in PurePosixPath(name).parts:
            source = source / part
            meta = source.lstat()
            if stat.S_ISLNK(meta.st_mode) or source.resolve() != source:
                return {"state": "invalid"}
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
            return {"state": "invalid"}
        digest = hashlib.sha256()
        decoder = codecs.getincrementaldecoder("utf-8-sig")() if count_text else None
        chars = 0
        with source.open("rb") as stream:
            if not os.path.samestat(meta, os.fstat(stream.fileno())):
                return {"state": "unavailable"}
            while True:
                chunk = stream.read(1024 * 1024)
                if decoder:
                    try:
                        chars += len(decoder.decode(chunk, final=not chunk))
                    except UnicodeDecodeError:
                        decoder = None
                if not chunk:
                    break
                digest.update(chunk)
        after = source.lstat()
        if (
            not os.path.samestat(meta, after)
            or meta.st_mtime_ns != after.st_mtime_ns
            or after.st_size != meta.st_size
            or after.st_nlink != 1
        ):
            return {"state": "unavailable"}
        return {
            "state": "present",
            "sha256": digest.hexdigest(),
            "bytes": meta.st_size,
            **({"chars": chars if decoder else None} if count_text else {}),
        }
    except FileNotFoundError:
        return {"state": "missing"}
    except (OSError, RuntimeError):
        return {"state": "unavailable"}


def snapshot(root, targets):
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise ValueError("案件の作業場所を確認できません")
    return {name: inspect_file(root, name, count) for name, count in targets.items()}


if __name__ == "__main__":
    print(json.dumps(snapshot(*json.load(sys.stdin))))
