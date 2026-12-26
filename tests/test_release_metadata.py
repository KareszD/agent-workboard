import hashlib
from pathlib import Path
import tempfile
import unittest

from scripts.verify_release_metadata import validate


class PublicationMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.archive = Path(self.temp.name) / "agent-workboard-v0.2.0.zip"
        self.companion = self.archive.with_suffix(".zip.sha256")
        self.archive.write_bytes(b"synthetic archive")
        self.companion.write_text("synthetic hash", encoding="ascii")
        self.metadata = {"tag_name": "v0.2.0", "prerelease": False, "draft": True,
                         "assets": [{"name": p.name, "state": "uploaded",
                                     "digest": "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()}
                                    for p in (self.archive, self.companion)]}

    def test_exact_metadata(self):
        validate(self.metadata, self.archive, "v0.2.0")

    def test_digest_required(self):
        self.metadata["assets"][0].pop("digest")
        with self.assertRaises(ValueError):
            validate(self.metadata, self.archive, "v0.2.0")

    def test_missing_asset_reject(self):
        self.metadata["assets"].pop()
        with self.assertRaises(ValueError):
            validate(self.metadata, self.archive, "v0.2.0")

    def test_wrong_tag_reject(self):
        with self.assertRaises(ValueError):
            validate(self.metadata, self.archive, "v0.3.0")


if __name__ == "__main__":
    unittest.main()
