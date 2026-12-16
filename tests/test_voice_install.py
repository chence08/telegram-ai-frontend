"""Installer tests use tiny synthetic archives and in-memory HTTP responses."""

import hashlib
import io
import runpy
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import group_voice

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/install-voice"
with patch.object(sys, "path", sys.path.copy()):
    installer = runpy.run_path(str(SCRIPT))


class VoiceInstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.archive = self.root / "fixture.tar.bz2"

    def fetch(self, content, status=200, byte_range=None):
        response = io.BytesIO(content)
        response.status = status
        response.headers = {"Content-Range": byte_range}
        with patch("urllib.request.urlopen", return_value=response) as request:
            installer["fetch"](
                self.archive, "https://example.invalid/fixture", 6, hashlib.sha256(b"abcdef").hexdigest()
            )
            return request

    def test_download_resume_and_cached_install(self):
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            self.fetch(b"abc")
        self.assertFalse(self.archive.exists())
        request = self.fetch(b"def", 206, "bytes 3-5/6")
        self.assertEqual(request.call_args.args[0].get_header("Range"), "bytes=3-")
        self.assertEqual(self.archive.read_bytes(), b"abcdef")
        self.fetch(b"").assert_not_called()

    def test_untrusted_archive_is_never_published(self):
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.fetch(b"abcdef"[::-1])
        with self.assertRaisesRegex(ValueError, "size"):
            self.fetch(b"abcdefg")
        with self.assertRaisesRegex(ValueError, "range"):
            self.fetch(b"def", 206, "bytes 0-2/6")
        self.assertFalse(self.archive.exists())
        self.fetch(b"abcdef")  # Server returned a full response despite the Range request.
        self.assertEqual(self.archive.read_bytes(), b"abcdef")

    def test_atomic_extraction_refuses_traversal_links_and_special_files(self):
        target = self.root / "fixture"
        for name, kind in (
            ("fixture/../escaped", tarfile.REGTYPE),
            ("wrong/model", tarfile.REGTYPE),
            ("fixture/link", tarfile.SYMTYPE),
            ("fixture/pipe", tarfile.FIFOTYPE),
            ("fixture/model", tarfile.REGTYPE),
        ):
            with self.subTest(name=name):
                with tarfile.open(self.archive, "w:bz2") as tar:
                    tar.addfile(tarfile.TarInfo("fixture/first"))
                    entry = tarfile.TarInfo(name)
                    entry.type = kind
                    tar.addfile(entry)
                if name == "fixture/model":
                    installer["unpack"](self.archive, target)
                    self.assertTrue((target / "model").is_file())
                else:
                    with self.assertRaises(ValueError):
                        installer["unpack"](self.archive, target)
                    self.assertEqual(list(self.root.iterdir()), [self.archive])

    def test_readiness_requires_runtime_and_both_models(self):
        py = self.root / "env/bin/python"
        py.parent.mkdir(parents=True)
        py.touch(mode=0o700)
        with patch.object(group_voice, "ROOT", self.root), patch.object(group_voice, "FFMPEG", [str(py)]):
            for folder, model in ((group_voice.ASR, "model.int8.onnx"), (group_voice.TTS, "model.onnx")):
                self.assertFalse(group_voice.available())
                path = self.root / "models" / folder / model
                path.parent.mkdir(parents=True)
                path.touch()
            self.assertTrue(group_voice.available())
            py.chmod(0o600)
            self.assertFalse(group_voice.available())
