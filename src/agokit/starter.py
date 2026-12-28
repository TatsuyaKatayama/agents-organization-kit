"""Install the packaged starter workspace into a draft without replacing local edits."""

import json
from difflib import unified_diff
from importlib.resources import files
from pathlib import PurePosixPath

GUIDE_DIR = "skills/agokit-management/references/"


def guide_sources():
    manifest = json.loads(
        (files("agokit") / "templates" / "initial.json").read_text(encoding="utf8")
    )
    return {
        PurePosixPath(path).stem: source
        for path, source in manifest.items()
        if path.startswith(GUIDE_DIR)
    }


def guide_paths(root, target):
    """Only ship known reference names belonging to the selected management skill."""
    if "agokit-management" in target.skills:
        for name in guide_sources():
            path = GUIDE_DIR + name + ".md"
            if (root / path).is_file():
                yield path


def member_guidance(text):
    guidance = (files("agokit") / "templates" / "member-guidance.md").read_text(encoding="utf8")
    return text.rstrip() + "\n\n" + guidance if guidance.strip() not in text else text


def install_files(root):
    root = root.resolve()
    bundle = files("agokit") / "templates"
    manifest = json.loads((bundle / "initial.json").read_text(encoding="utf8"))
    report = {"added": [], "skipped": [], "diff": {}, "scope": "draft"}
    for dest, source in manifest.items():
        relative = PurePosixPath(dest)
        if relative.is_absolute() or ".." in relative.parts or ":" in dest or "\\" in dest:
            raise ValueError("標準ファイルの配置先が不正です")
        target = root / relative
        if target.resolve() != target or target.is_symlink():
            raise ValueError(f"リンク先には展開できません: {dest}")
        target.parent.mkdir(parents=True, exist_ok=True)
        expected = (bundle / source).read_text(encoding="utf8")
        if dest.startswith("agents/"):
            expected = member_guidance(expected)
        try:
            with target.open("x", encoding="utf8", newline="\n") as out:
                out.write(expected)
        except FileExistsError:
            report["skipped"].append(dest)
            current = target.read_text(encoding="utf8")
            if current != expected:
                report["diff"][dest] = list(
                    unified_diff(
                        current.splitlines(keepends=True),
                        expected.splitlines(keepends=True),
                        fromfile=dest,
                        tofile="standard/" + dest,
                    )
                )
        else:
            report["added"].append(dest)
    return report
