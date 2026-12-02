import io
import os
import resource
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import wave
import zlib
from contextlib import contextmanager
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from helpers import CFG, UPSTREAM_TOOLS, FakeUpstream
import broker
import file_jobs
import mcp


def png(width, height, color):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\x00" + color * width) * height)) + chunk(b"IEND", b""))


class FileJobs(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.docs = {mid: (".jpg", f"photo {mid}".encode(), None) for mid in range(1, 17)}
        self.payload = None
        self.upstream = FakeUpstream([*UPSTREAM_TOOLS, "download_media"], {
            "get_message_context": lambda args: {"results": [{"id": args["message_id"]}]},
            "download_media": self.download, "send_file": self.send,
        })
        self.run = self.new_run()

    def new_run(self, **overrides):
        args = dict(chat=100, scope="owner", private=True, files_dir=str(self.root))
        return broker.Run(self.upstream, CFG, **(args | overrides))

    def download(self, args):
        self.assertEqual(set(args), {"file_path", "chat_id", "message_id", "include_metadata"})
        self.assertEqual(args["chat_id"], 100)
        self.assertIs(args["include_metadata"], True)
        suffix, data, name = self.docs[args["message_id"]]
        path = Path(args["file_path"]).with_suffix(suffix)
        self.assertEqual(path.parent.parent, self.root)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        path.write_bytes(data)
        return {"path": str(path), "original_filename": name, "size_bytes": len(data), "sha256": "unused"}

    def send(self, args):
        self.assertEqual(args["chat_id"], 100)
        self.assertEqual(args["parse_mode"], "plain")
        self.assertIs(args["force_document"], True)
        path = Path(args["file_path"])
        self.assertEqual(path.parent.parent, self.root)
        self.payload = path.read_bytes()
        return f"File sent to chat 100 from {path}.\nMessageIDs: [56]"

    def job(self, fmt, ids, **args):
        result = self.run.call(file_jobs.TOOL, {"format": fmt, "message_ids": ids, **args})
        self.assertEqual(list(self.root.iterdir()), [])
        return result

    def assert_error(self, result, message):
        self.assertTrue(result["isError"], result)
        self.assertIn(message, result["content"][0]["text"])

    def test_catalog_and_calls_are_owner_dm_only(self):
        self.assertIn(file_jobs.TOOL, self.run.catalog)
        for override in ({"scope": "chat", "chat": 101},
                         {"scope": "chat", "private": False, "chat": -200, "by_owner": True},
                         {"scope": "relay", "message_id": 1},
                         {"private": False}, {"by_owner": False}, {"files_dir": None}):
            with self.subTest(override=override):
                run = self.new_run(**override)
                self.assertNotIn(file_jobs.TOOL, run.catalog)
                self.assert_error(run.call(file_jobs.TOOL, {}), "not available")
        self.run.searched = True
        self.assert_error(self.job("zip", [1]), "After a web search")
        self.assertFalse(self.upstream.calls)
        self.upstream.tools = UPSTREAM_TOOLS
        self.assertNotIn(file_jobs.TOOL, self.new_run().catalog)

    def test_zip_sends_all_sixteen_in_requested_order_with_safe_unique_names(self):
        self.docs[2] = (".txt", b"doc", "../../bad:?.txt")
        self.docs[3] = (".ogg", b"voice", "C:\\tmp\\bad:?.txt")
        self.docs[4] = (".mp4", b"video", None)
        ids = [2, 3, 4, 1, *range(5, 17)]
        result = self.job("zip", ids, caption="*literal*")
        self.assertFalse(result["isError"], result)
        self.assertNotIn(str(self.root), str(result))
        self.assertEqual(self.run.sent, 1)
        self.assertTrue(self.run.effects)
        self.assertEqual([args["message_id"] for name, args in self.upstream.calls if name == "download_media"], ids)
        self.assertEqual(self.upstream.calls[-1][1]["caption"], "*literal*")
        with ZipFile(io.BytesIO(self.payload)) as archive:
            names = archive.namelist()
            self.assertEqual(names[:4], ["01-bad__.txt", "02-bad__.txt", "03-input-03.mp4", "04-input-04.jpg"])
            self.assertEqual([archive.read(name) for name in names], [self.docs[mid][1] for mid in ids])

    def test_rejects_invalid_arguments_before_any_io(self):
        for fmt, ids, args in [("zip", [], {}), ("zip", [1, 1], {}), ("zip", [True], {}), ("zip", ["1"], {}),
                               ("zip", list(range(1, 34)), {}), ("pdf", [1], {"path": "/tmp"}),
                               ("zip", [1], {"chat_id": 101}), ("mp3", [1, 2], {}),
                               ("jpg", [1], {"max_side": 50_000}), ("zip", [1], {"caption": "a" * 501}),
                               ("zip", [1], {"max_side": 600}), ("tiff", [1], {})]:
            with self.subTest(fmt=fmt, ids=ids, args=args):
                self.assertTrue(self.job(fmt, ids, **args)["isError"])
        self.assertFalse(self.upstream.calls)

    def test_cleans_up_on_download_failures_and_uses_no_partial_result(self):
        def protected(args):
            return self.download(args) if args["message_id"] == 1 else "Saving this Telegram attachment is restricted."

        self.upstream.answers["download_media"] = protected
        self.assert_error(self.job("zip", [1, 2]), "Telegram restricts saving")
        self.assertEqual([name for name, _ in self.upstream.calls],
                         ["get_message_context", "download_media"] * 2)
        self.assertFalse(self.run.effects)

    def test_rejects_multiple_embedded_attachments_before_downloading(self):
        self.upstream.answers["get_message_context"] = {"results": [
            {"id": 1, "rich_media": [
                {"type": "photo", "id": "9007199254740993"}, {"type": "photo", "id": "9007199254740994"},
            ]},
        ]}
        with patch.object(file_jobs.shutil, "which", return_value="/test/ffmpeg"):
            for fmt in ("zip", "pdf"):
                with self.subTest(fmt=fmt):
                    self.upstream.calls.clear()
                    self.assert_error(self.job(fmt, [1]), "rich post with multiple embedded attachments")
                    self.assertEqual(self.upstream.calls, [
                        ("get_message_context", {"chat_id": 100, "message_id": 1, "context_size": 0}),
                    ])
                    self.assertFalse(self.run.effects)

    def test_cannot_download_if_requested_message_metadata_is_missing(self):
        self.upstream.answers["get_message_context"] = {"results": [{"id": 2}]}
        self.assert_error(self.job("zip", [1]), "Could not verify attachments")
        self.assertEqual([name for name, _ in self.upstream.calls], ["get_message_context"])

    def test_refuses_outside_paths_symlinks_and_size_mismatches(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())) / "outside.jpg"
        outside.write_text("private")

        def symlink(args):
            path = Path(args["file_path"]).with_suffix(".jpg")
            path.symlink_to(outside)
            return {"path": str(path), "size_bytes": 7}

        for answer in ({"path": str(outside), "size_bytes": 7}, symlink,
                       lambda args: self.download(args) | {"size_bytes": 0}):
            self.upstream.answers["download_media"] = answer
            self.assertTrue(self.job("zip", [1])["isError"])
        self.assertEqual(outside.read_text(), "private")
        self.assertFalse(self.run.effects)

    def test_limits_total_input_and_output(self):
        with patch.object(file_jobs, "MAX_BYTES", 16):
            self.assert_error(self.job("zip", [1, 2, 3]), "total input limit")
            self.assert_error(self.job("zip", [1]), "output limit")
        self.assertFalse(self.run.effects)

    def test_does_not_count_upload_error_as_a_send(self):
        def disconnect(_):
            raise TimeoutError

        for answer in ("File too large", "File sent to chat 101 from /unexpected/path.", disconnect,
                       {"content": [{"type": "text", "text": "upload failed"}], "isError": True}):
            self.upstream.answers["send_file"] = answer
            self.assert_error(self.job("zip", [1]), "delivery was not confirmed")
            self.assertTrue(self.run.effects)
            self.assertEqual(self.run.sent, 0)

    def test_delivery_confirmation_requires_one_positive_message_id(self):
        for ids in ("", "MessageIDs: [null]", "MessageIDs: []", "MessageIDs: [0]", "MessageIDs: [-1]",
                    'MessageIDs: ["56"]', "MessageIDs: [true]", "MessageIDs: [1.5]", "MessageIDs: [1, 2]"):
            with self.subTest(ids=ids):
                self.upstream.answers["send_file"] = (
                    lambda args: f"File sent to chat 100 from {args['file_path']}.\n{ids}")
                self.assert_error(self.job("zip", [1]), "delivery was not confirmed")
                self.assertTrue(self.run.effects)
                self.assertEqual(self.run.sent, 0)

    def test_truncated_http_download_schedules_cleanup_and_send_is_unconfirmed(self):
        class TruncatedResponse:
            headers = {}

            def read(self):
                raise IncompleteRead(b"partial")

        @contextmanager
        def truncated(*args, **kwargs):
            yield TruncatedResponse()

        client = mcp.Mcp("http://example.test/mcp")

        def incomplete_tool(name):
            client.sid = "test"
            return lambda args: client.tool_result(name, args, deadline=time.monotonic() + 10)

        with patch.object(mcp._RequestDeadline, "open", truncated):
            self.upstream.answers["download_media"] = incomplete_tool("download_media")
            with patch.object(file_jobs.threading, "Timer") as timer:
                self.assert_error(self.job("zip", [1]), "Download failed")
                timer.return_value.start.assert_called_once()
            self.assertFalse(self.run.effects)
            self.upstream.answers["download_media"] = self.download
            self.upstream.answers["send_file"] = incomplete_tool("send_file")
            self.assert_error(self.job("zip", [1]), "delivery was not confirmed")
            self.assertTrue(self.run.effects)
            self.assertEqual(self.run.sent, 0)

    def test_job_start_sweeps_only_old_job_directories(self):
        stale = self.root / ".agent-media-stale"
        recent = self.root / ".agent-media-recent"
        unrelated = self.root / "other-directory"
        link = self.root / ".agent-media-link"
        for path in (stale, recent, unrelated):
            path.mkdir()
            (path / "attachment").touch()
        old = time.time() - file_jobs.STALE_JOB_SECONDS - 60
        link.symlink_to(unrelated, target_is_directory=True)
        for path in (stale, unrelated, link):
            os.utime(path, (old, old), follow_symlinks=False)
        result = self.run.call(file_jobs.TOOL, {"format": "zip", "message_ids": [1]})
        self.assertFalse(result["isError"], result)
        self.assertEqual(set(self.root.iterdir()), {recent, unrelated, link})
        self.assertTrue((link / "attachment").is_file())

    def test_download_and_job_timeouts(self):
        def stalled(args):
            self.download(args)
            raise TimeoutError

        self.upstream.answers["download_media"] = stalled
        with patch.object(file_jobs.threading, "Timer") as timer:
            self.assert_error(self.job("zip", [1]), "Download timed out")
            _, cleanup = timer.call_args.args
            cleanup_args = timer.call_args.kwargs["args"]
            cleanup_kwargs = timer.call_args.kwargs["kwargs"]
            (directory,) = cleanup_args
            directory.mkdir()
            (directory / "late.jpg").touch()
            cleanup(*cleanup_args, **cleanup_kwargs)
            self.assertEqual(list(self.root.iterdir()), [])
        with patch.object(file_jobs, "JOB_SECONDS", 0):
            self.assert_error(self.job("zip", [1]), "job timed out")
        self.assertFalse(self.run.effects)

    def test_message_check_download_and_send_share_the_job_deadline(self):
        with patch.object(file_jobs, "JOB_SECONDS", 10):
            with patch.object(self.upstream, "tool_result", wraps=self.upstream.tool_result) as call:
                self.assertFalse(self.job("zip", [1])["isError"])
        self.assertEqual(call.call_count, 3)
        deadline = call.call_args_list[0].kwargs["deadline"]
        self.assertEqual([request.kwargs["deadline"] for request in call.call_args_list], [deadline] * 3)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_ordered_pdf_and_real_image_conversion(self):
        # Extension and MIME assumptions cannot determine a decoder. These bytes are PNG.
        self.docs[1] = (".jpg", png(80, 40, b"\xff\x00\x00"), "red.jpg")
        self.docs[2] = (".png", png(40, 80, b"\x00\xff\x00"), None)
        result = self.job("pdf", [2, 1])
        self.assertFalse(result["isError"], result)
        self.assertTrue(self.payload.startswith(b"%PDF-1.4"))
        self.assertIn(b"/Count 2", self.payload)
        self.assertLess(self.payload.index(b"/Width 40 /Height 80"), self.payload.index(b"/Width 80 /Height 40"))
        output = self.job("png", [1], max_side=32)
        self.assertFalse(output["isError"], output)
        self.assertEqual(struct.unpack_from(">II", self.payload, 16), (32, 16))
        for fmt, header in (("jpg", b"\xff\xd8"), ("webp", b"RIFF")):
            output = self.job(fmt, [2])
            self.assertFalse(output["isError"], output)
            self.assertTrue(self.payload.startswith(header))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_real_mp3_conversion_and_rejects_playlist(self):
        sample = io.BytesIO()
        with wave.open(sample, "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            f.writeframes(b"\x00\x00" * 8000)
        self.docs[1] = (".wav", sample.getvalue(), None)
        result = self.job("mp3", [1])
        self.assertFalse(result["isError"], result)
        self.assertTrue(self.payload.startswith(b"ID3"))
        self.docs[2] = (".m3u8", b"#EXTM3U\n#EXTINF:1,\nhttps://example.test/a.ts\n#EXT-X-ENDLIST\n", None)
        self.assert_error(self.job("mp3", [2]), "conversion failed")
        self.assertEqual(self.run.sent, 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_mp3_with_empty_audio_is_not_uploaded(self):
        sample = io.BytesIO()
        with wave.open(sample, "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        self.docs[1] = (".wav", sample.getvalue(), None)
        self.assert_error(self.job("mp3", [1]), "conversion failed")
        self.assertNotIn("send_file", [name for name, _ in self.upstream.calls])
        self.assertFalse(self.run.effects)

    def test_ffmpeg_child_caps_address_space_and_input_streams(self):
        self.docs[1] = (".png", png(2, 2, b"\xff\x00\x00"), None)
        parent_limit = resource.getrlimit(resource.RLIMIT_AS)
        run_child = subprocess.run

        def check_limits(command, *, preexec_fn, **kwargs):
            self.assertEqual(command[command.index("-max_alloc") + 1], str(128 * 1024**2))
            self.assertEqual(command[command.index("-max_streams") + 1], str(file_jobs.FFMPEG_MAX_STREAMS))
            self.assertLess(command.index("-max_streams"), command.index("-i"))
            result = run_child([sys.executable, "-c", "import resource; print(*resource.getrlimit(resource.RLIMIT_AS))"],
                               preexec_fn=preexec_fn, capture_output=True, text=True, check=True, timeout=5)
            expected = file_jobs.FFMPEG_ADDRESS_SPACE
            if parent_limit[0] != resource.RLIM_INFINITY:
                expected = min(expected, parent_limit[0])
            self.assertEqual(result.stdout.split(), [str(expected)] * 2)
            Path(command[-1]).write_bytes(b"converted")

        with patch.object(file_jobs.shutil, "which", return_value="/test/ffmpeg"):
            with patch.object(file_jobs.subprocess, "run", side_effect=check_limits):
                self.assertFalse(self.job("png", [1])["isError"])
        self.assertEqual(resource.getrlimit(resource.RLIMIT_AS), parent_limit)

    def test_rejects_invalid_image_and_cleans_up_on_conversion_timeout(self):
        with patch.object(file_jobs.shutil, "which", return_value="/test/ffmpeg"):
            self.assert_error(self.job("pdf", [1]), "Expected a JPEG")
            self.docs[1] = (".png", png(2, 2, b"\xff\x00\x00"), None)
            with patch.object(file_jobs.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 20)) as run:
                self.assert_error(self.job("pdf", [1]), "conversion timed out")
                command = run.call_args.args[0]
                self.assertIn("-protocol_whitelist", command)
                self.assertEqual(command[command.index("-format_whitelist") + 1], "png_pipe")
                self.assertEqual(run.call_args.kwargs["env"], {"LANG": "C"})
        self.assertFalse(self.run.effects)

    def test_zip_works_without_ffmpeg_and_pdf_explains_its_absence(self):
        with patch.object(file_jobs.shutil, "which", return_value=None):
            self.assert_error(self.job("pdf", [1]), "Install ffmpeg")
            self.assertFalse(self.upstream.calls)
            self.assertFalse(self.job("zip", [1])["isError"])


if __name__ == "__main__":
    unittest.main()
