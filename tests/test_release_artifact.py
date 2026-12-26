import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts.build_release import ROOT_FILES, SCRIPT_FILES, build


class ReleaseArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        for name in (*ROOT_FILES, *SCRIPT_FILES, "board/__init__.py", "board/__main__.py",
                     "board/version.py", "board/maintenance.py", "board/auth.py", "board/domain.py", "board/http.py", "web/index.html", "web/style.css", "web/app.js"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("0.2.0\n" if name == "VERSION" else "# synthetic\n", encoding="utf-8")
        (self.source / "data").mkdir()
        (self.source / "data" / "secret.sqlite3").write_bytes(b"synthetic-private-database")
        (self.source / ".env").write_text("SYNTHETIC_SECRET=never-publish", encoding="utf-8")
        (self.source / "scripts" / "supervisor.py").write_text("# immutable base only", encoding="utf-8")

    def test_actual_repository_package_accepted_by_supervisor(self):
        from scripts.supervisor import verify_and_stage, verify_slot
        source = Path(__file__).resolve().parents[1]
        version = (source / "VERSION").read_text(encoding="utf-8").strip()
        archive, _, digest = build(source, self.root / "actual-dist", "v" + version)
        releases = self.root / "releases"
        releases.mkdir()
        pointer = verify_and_stage(archive, digest, version, releases)
        slot = verify_slot(releases, pointer)
        self.assertEqual(pointer["version"], version)
        self.assertFalse((slot / "scripts" / "supervisor.py").exists())
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        result = subprocess.run([sys.executable, "-B", "-m", "board", "--version"],
                                cwd=slot, env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), version)
        self.assertEqual(verify_slot(releases, pointer), slot)

    def test_exact_manifest_and_reproducibility(self):
        archive, checksum, digest = build(self.source, self.root / "dist1", "v0.2.0")
        second, _, second_digest = build(self.source, self.root / "dist2", "v0.2.0")
        self.assertEqual(digest, second_digest)
        self.assertEqual(archive.read_bytes(), second.read_bytes())
        self.assertEqual(checksum.read_text(encoding="ascii").strip(),
                         digest + "  " + archive.name)
        with zipfile.ZipFile(archive) as z:
            m = json.loads(z.read("manifest.json"))
            self.assertEqual((m["schema"], m["supervisor_api"], m["version"], m["tag"]), (1, 1, "0.2.0", "v0.2.0"))
            self.assertEqual(set(z.namelist()), set(m["files"]) | {"manifest.json"})
            for name, h in m["files"].items():
                self.assertEqual(hashlib.sha256(z.read(name)).hexdigest(), h)
                self.assertFalse(name.startswith("data/") or name.startswith("."))
            self.assertNotIn(".env", z.namelist())
            self.assertNotIn("scripts/supervisor.py", z.namelist())

    def test_version_tag_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            build(self.source, self.root / "dist", "v0.3.0")

    def test_no_overwrite(self):
        existing, _, digest = build(self.source, self.root / "dist", "v0.2.0")
        with self.assertRaises(FileExistsError):
            build(self.source, self.root / "dist", "v0.2.0")
        self.assertEqual(hashlib.sha256(existing.read_bytes()).hexdigest(), digest)

    def test_refuse_unlisted_web_content(self):
        (self.source / "web" / "private.sqlite3").write_bytes(b"not runtime")
        with self.assertRaises(ValueError):
            build(self.source, self.root / "dist", "v0.2.0")

    def test_required_entrypoint(self):
        (self.source / "board" / "__main__.py").unlink()
        with self.assertRaises(ValueError):
            build(self.source, self.root / "dist", "v0.2.0")


if __name__ == "__main__":
    unittest.main()
