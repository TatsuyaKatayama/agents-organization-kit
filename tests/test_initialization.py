from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agokit import organization
from agokit.ledger import read_only
from agokit.organization import Organization, initialize


class InitializationTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "external" / "user"

    def test_external(self):
        result = initialize(self.root)
        self.assertEqual(result["root"], str(self.root))
        self.assertFalse((self.root / ".agokit").exists())
        self.assertTrue((self.root / "workflows").is_dir())
        self.assertEqual(Organization.load(self.root).name, "user")
        skill = (self.root / "skills/agokit-management/SKILL.md").read_text(encoding="utf8")
        expected = files("agokit") / "templates" / "management.md"
        self.assertEqual(skill, expected.read_text(encoding="utf8"))
        for term in ("同じ領域", "別ホスト", "省略範囲", "振り返り", "コア層"):
            self.assertIn(term, skill)

    def test_git_metadata(self):
        git = self.root / ".git"
        git.mkdir(parents=True)
        (git / "HEAD").write_bytes(b"original")
        initialize(self.root, with_ledger=True)
        with read_only(Organization.load(self.root)) as ledger:
            self.assertNotIn(".init-", "\n".join(ledger.db.iterdump()))
            self.assertEqual(ledger.status()["organization"], "user")
        self.assertEqual((git / "HEAD").read_bytes(), b"original")

    def test_empty_directory(self):
        self.root.mkdir(parents=True)
        initialize(self.root, with_ledger=True)
        self.assertEqual(Organization.load(self.root).name, self.root.name)
        self.assertTrue((self.root / ".agokit/management.db").is_file())

    def test_nonempty_directory(self):
        self.root.mkdir(parents=True)
        existing = self.root / "notes.txt"
        existing.write_bytes(b"original")
        with self.assertRaises(ValueError):
            initialize(self.root, with_ledger=True)
        self.assertEqual(list(self.root.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"original")

    def test_file_target(self):
        self.root.parent.mkdir()
        self.root.write_bytes(b"mine")
        with self.assertRaises(ValueError):
            initialize(self.root)
        self.assertEqual(self.root.read_bytes(), b"mine")

    def test_ledger_failure(self):
        with patch("agokit.ledger.connect", side_effect=OSError), self.assertRaises(OSError):
            initialize(self.root, with_ledger=True)
        self.assertFalse(self.root.parent.exists())

    def test_interrupted_copy(self):
        git = self.root / ".git"
        git.mkdir(parents=True)
        (git / "HEAD").write_bytes(b"original")
        with patch("shutil.copyfileobj", side_effect=OSError), self.assertRaises(OSError):
            initialize(self.root)
        self.assertEqual(list(self.root.iterdir()), [git])
        self.assertEqual((git / "HEAD").read_bytes(), b"original")

    def test_concurrent_writer(self):
        check = organization._check_empty

        def race(root, stage=None):
            check(root, stage)
            if stage:
                (root / "organization.yaml").write_bytes(b"other")

        with patch.object(organization, "_check_empty", race), self.assertRaises(FileExistsError):
            initialize(self.root)
        self.assertEqual(list(self.root.iterdir()), [self.root / "organization.yaml"])
        self.assertEqual((self.root / "organization.yaml").read_bytes(), b"other")
