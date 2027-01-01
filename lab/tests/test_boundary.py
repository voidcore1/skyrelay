"""The lab may use only what an outsider could, and the product does not know the lab."""
import ast
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
ROOT = LAB.parent
ALLOWED = sys.stdlib_module_names | {"yaml", "websockets", "skyrelay_lab"}
PRODUCT = ("lib", "apps", "web")


def tracked(root, folder):
    """Files Git knows in one folder, so that installed packages and build output stay out."""
    listed = subprocess.run(
        ["git", "-C", root, "ls-files", "-z", "--", folder], check=True, capture_output=True, text=True
    ).stdout
    files = [root / name for name in listed.split("\0") if name]
    if not files:
        raise AssertionError(f"no tracked files in {folder}/, so nothing was checked")
    return files


def foreign_imports(root):
    found = []
    for path in tracked(root, "lab"):
        if path.suffix != ".py":
            continue
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            else:
                continue
            found += [f"{path.name}:{node.lineno} {n}" for n in names if n.split(".")[0] not in ALLOWED]
    return found


def mentions_of_the_lab(root):
    return [
        str(path.relative_to(root))
        for folder in PRODUCT
        for path in tracked(root, folder)
        if any(word in path.read_bytes() for word in (b"lab/", b"skyrelay_lab"))
    ]


class Boundary(unittest.TestCase):
    def test_lab_imports_only_its_own_code(self):
        self.assertEqual(foreign_imports(ROOT), [])

    def test_product_does_not_mention_the_lab(self):
        self.assertEqual(mentions_of_the_lab(ROOT), [])


class BoundaryChecksCatchViolations(unittest.TestCase):
    """The two checks above, on a small repo made to break the rules."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        subprocess.run(["git", "init", "-q", self.root], check=True)
        for path in ("lab/a.py", "lib/a.cpp", "apps/a.cpp", "web/a.ts"):
            self.write(path, "")

    def write(self, path, text, track=True):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        if track:
            subprocess.run(["git", "-C", self.root, "add", "-f", path], check=True)

    def test_foreign_imports_are_found(self):
        self.write("lab/deep/b.py", "def f():\n    import numpy.linalg, json\n")
        self.write("lab/c.py", "from tools.codegen import idl2gen\n")
        self.assertEqual(foreign_imports(self.root), ["c.py:1 tools.codegen", "b.py:2 numpy.linalg"])

    def test_allowed_imports_pass(self):
        self.write("lab/b.py", "import os.path, yaml\nfrom websockets.sync import client\nfrom . import a\n")
        self.assertEqual(foreign_imports(self.root), [])

    def test_mentions_are_found(self):
        self.write("lib/b.hpp", "// see lab/README.md\n")
        self.write("apps/b.cpp", "")
        self.write("web/b.ts", "import 'skyrelay_lab'\n")
        self.assertEqual(mentions_of_the_lab(self.root), ["lib/b.hpp", "web/b.ts"])

    def test_untracked_files_are_left_out(self):
        self.write("lab/.venv/numpy.py", "import numpy\n", track=False)
        self.write("web/node_modules/x.js", "lab/\n", track=False)
        self.assertEqual(foreign_imports(self.root) + mentions_of_the_lab(self.root), [])

    def test_a_folder_without_files_is_not_a_pass(self):
        subprocess.run(["git", "-C", self.root, "rm", "-q", "-f", "web/a.ts"], check=True)
        with self.assertRaisesRegex(AssertionError, "web/"):
            mentions_of_the_lab(self.root)


class StartingTheLab(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def start(self, command, cwd):
        return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=30)

    def assert_says_how_to_use_it(self, done):
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(done.stdout, "")
        self.assertIn("lab judge FOLDER", done.stderr)
        self.assertIn("only command so far", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_from_any_folder_and_through_a_link(self):
        link = self.folder / "my lab"
        link.symlink_to(LAB / "lab")
        # Python looks in the current folder first unless told not to.
        (self.folder / "skyrelay_lab").mkdir()
        (self.folder / "skyrelay_lab" / "__init__.py").touch()
        (self.folder / "skyrelay_lab" / "__main__.py").write_text("raise SystemExit('the wrong lab')")
        for command in ([LAB / "lab"], [link], ["./my lab"], [LAB / "lab", "run", "x.yaml"]):
            with self.subTest(command=command):
                self.assert_says_how_to_use_it(self.start(command, self.folder))

    def test_uses_its_own_python_when_there_is_one(self):
        copy = self.folder / "copy"
        copy.mkdir()
        shutil.copy(LAB / "lab", copy / "lab")
        shutil.copytree(LAB / "skyrelay_lab", copy / "skyrelay_lab")
        self.assert_says_how_to_use_it(self.start([copy / "lab"], self.folder))
        python = copy / ".venv" / "bin" / "python3"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\necho "its own python: $*"\n')
        python.chmod(0o755)
        done = self.start([copy / "lab", "run", "a b.yaml"], self.folder)
        self.assertEqual((done.returncode, done.stdout), (0, "its own python: -P -m skyrelay_lab run a b.yaml\n"))


if __name__ == "__main__":
    unittest.main()
