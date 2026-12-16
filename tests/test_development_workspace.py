import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import yaml

from operations.development.workspace import FOLDERS, read_copy, record


class WorkspaceTest(TestCase):
    def test_handoff(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        work = "20261217_001_管理改善"

        def store(version, body):
            return record(
                root,
                work,
                FOLDERS[2],
                "担当",
                "中間",
                version,
                body,
                revision="abc",
                artifact=3,
                state="引継保留",
            )

        first = store("v001", b"resume after step 2")
        store("v002", b"later")
        index = yaml.safe_load((root / "management/index.yaml").read_text(encoding="utf8"))
        self.assertEqual(len(index["entries"]), 2)
        self.assertRegex(first["path"], r"03_intermediate/\d{8}_\d{6}_担当_中間_v001.md$")
        digest = hashlib.sha256(b"resume after step 2").hexdigest()

        def resume(version="v001"):
            return read_copy(
                root, index["entries"][0], version=version, revision="abc", digest=digest
            )

        with self.assertRaises(ValueError):
            store("v001", b"overwrite")
        with self.assertRaises(ValueError):
            resume("v002")
        with (
            patch.object(Path, "read_bytes", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            resume()
        self.assertEqual(resume(), b"resume after step 2")
        (root / first["path"]).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            resume()

    def test_skills(self):
        base = Path(__file__).resolve().parents[1]
        skill = (base / "src/agokit/templates/management.md").read_text(encoding="utf8")
        for term in ("同じ領域", "別ホスト", "省略範囲", "振り返り", "コア層"):
            self.assertIn(term, skill)
        spec = yaml.safe_load(
            (base / "operations/development/roles.yaml").read_text(encoding="utf8")
        )
        for folder in FOLDERS:
            self.assertIn(folder, spec["cycle"])
        for role, term in zip(
            ("secretary", "architect", "lead", "implementer", "tester", "reviewer"),
            ("管理表", "未決事項", "交代条件", "再開地点", "SHA-256", "仮説"),
            strict=True,
        ):
            self.assertIn(term, spec["agents"][role]["procedure"])
