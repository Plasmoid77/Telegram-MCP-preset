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

GROUP = -100200


class MediaUpstream(FakeUpstream):
    def catalog(self):
        tools = super().catalog()
        for tool in tools:
            if tool["name"] == "send_file":
                tool["inputSchema"]["properties"] = {"topic_id": {"type": "integer"}}
        return tools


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
        self.meta = {}  # message id -> extra get_message_context fields (sender_id, reply_to, grouped_id)
        self.upstream = MediaUpstream([*UPSTREAM_TOOLS, "download_media"], {
            "get_message_context": lambda args: {"results": [self.row(args["message_id"])]},
            "download_media": self.download, "send_file": self.send,
        })
        self.run = self.new_run()

    def new_run(self, **overrides):
        args = dict(chat=100, scope="owner", private=True, files_dir=str(self.root))
        return broker.Run(self.upstream, CFG, **(args | overrides))

    def group_run(self, **overrides):
        return self.new_run(**(dict(chat=GROUP, scope="chat", private=False, group_requests={81: None}) | overrides))

    def download(self, args):
        self.assertEqual(set(args), {"file_path", "chat_id", "message_id", "include_metadata"})
        self.assertEqual(args["chat_id"], self.run.chat)
        self.assertIs(args["include_metadata"], True)
        suffix, data, name = self.docs[args["message_id"]]
        path = Path(args["file_path"]).with_suffix(suffix)
        self.assertEqual(path.parent.parent, self.root)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        path.write_bytes(data)
        return {"path": str(path), "original_filename": name, "size_bytes": len(data), "sha256": "unused"}

    def send(self, args):
        self.assertEqual(args["chat_id"], self.run.chat)
        self.assertEqual(args["parse_mode"], "plain")
        self.assertIs(args["force_document"], True)
        path = Path(args["file_path"])
        self.assertEqual(path.parent.parent, self.root)
        self.payload = path.read_bytes()
        return f"File sent to chat {self.run.chat} from {path}.\nMessageIDs: [56]"

    def row(self, mid):
        """What get_message_context reports: by default every message is the owner's (100)."""
        return {"id": mid, "sender_id": 100, **self.meta.get(mid, {})}

    def job(self, fmt, ids, **args):
        result = self.run.call(file_jobs.TOOL, {"format": fmt, "message_ids": ids, **args})
        self.assertEqual(list(self.root.iterdir()), [])
        return result

    def assert_error(self, result, message):
        self.assertTrue(result["isError"], result)
        self.assertIn(message, result["content"][0]["text"])

    def test_catalog_denies_guest_dm_and_relay_and_keeps_owner_dm_restrictions(self):
        self.assertIn(file_jobs.TOOL, self.run.catalog)
        for override in ({"scope": "chat", "chat": 101},
                         {"scope": "relay", "message_id": 1},
                         {"scope": "relay", "private": False, "chat": GROUP, "message_id": 1},
                         {"by_owner": False}, {"files_dir": None}):
            with self.subTest(override=override):
                run = self.new_run(**override)
                self.assertNotIn(file_jobs.TOOL, run.catalog)
                self.assert_error(run.call(file_jobs.TOOL, {}), "not available")
        self.run.searched = True
        self.assert_error(self.job("zip", [1]), "After a web search")
        self.assertFalse(self.upstream.calls)
        self.upstream.tools = UPSTREAM_TOOLS
        self.assertNotIn(file_jobs.TOOL, self.new_run().catalog)

    def test_group_member_and_owner_can_process_only_in_the_current_group(self):
        for scope, by_owner in (("chat", False), ("chat", True), ("owner", True)):
            with self.subTest(scope=scope, by_owner=by_owner):
                self.run = self.group_run(scope=scope, by_owner=by_owner)
                self.upstream.calls.clear()
                self.assertIn(file_jobs.TOOL, self.run.catalog)
                for raw in ("send_file", "download_media", "read_file", "call_telegram_tool"):
                    self.assertNotIn(raw, self.run.catalog)
                self.assert_error(self.run.call("get_history", {"chat_id": 100}), "Blocked")
                for override in ({"chat_id": 100}, {"topic_id": 100}, {"reply_to": 100}, {"request_id": 100}):
                    self.assertTrue(self.job("zip", [1], **override)["isError"])
                self.assert_error(self.job("zip", [{"chat_id": 100, "message_id": 1}]), "Telegram message IDs")
                self.assertFalse(self.upstream.calls)
                self.assertFalse(self.job("zip", [1])["isError"])
                self.assertEqual(self.run.sent, 1)
                self.assertEqual([(name, args["chat_id"]) for name, args in self.upstream.calls],
                                 [("get_message_context", GROUP), ("get_message_context", GROUP),
                                  ("get_media_info", GROUP), ("download_media", GROUP), ("send_file", GROUP)])

    def test_message_id_that_exists_only_in_another_chat_is_rejected(self):
        self.run = self.group_run()
        self.upstream.answers["get_message_context"] = (
            lambda args: {"results": [{"id": 90}] if args["chat_id"] == 100 else
                          [self.row(81)] if args["message_id"] == 81 else []})
        self.assert_error(self.job("zip", [90]), "Could not verify attachments for message 90")
        self.assertEqual(self.upstream.calls[-1],
                         ("get_message_context", {"chat_id": GROUP, "message_id": 90, "context_size": 0}))

    def test_group_needs_upstream_file_reply_support(self):
        with patch.object(self.upstream, "catalog", return_value=FakeUpstream(self.upstream.tools).catalog()):
            self.assertNotIn(file_jobs.TOOL, self.group_run().catalog)
            self.assertIn(file_jobs.TOOL, self.new_run().catalog)

    def test_group_routing_uses_forum_topic_or_request_id(self):
        for topic, target in ((None, 81), (1, 81), (33, 33)):
            with self.subTest(topic=topic):
                self.run = self.group_run(group_requests={81: topic})
                self.assertFalse(self.job("zip", [1])["isError"])
                self.assertEqual(self.upstream.calls[-1][1]["topic_id"], target)
        self.run = self.group_run(group_requests={81: 31, 82: 32})
        self.upstream.calls.clear()
        self.assert_error(self.job("zip", [1]), "multiple addressed requests")
        self.assert_error(self.job("zip", [1], request_id=32), "addressed to the bot")
        self.assertFalse(self.upstream.calls)
        self.assertFalse(self.job("zip", [1], request_id=82)["isError"])
        self.assertEqual(self.upstream.calls[-1][1]["topic_id"], 32)

    def test_group_caps_file_count_and_input_and_output_sizes(self):
        self.run = self.group_run()
        schema = self.run.catalog[file_jobs.TOOL]["inputSchema"]["properties"]
        self.assertEqual(schema["message_ids"]["maxItems"], 16)
        self.assert_error(self.job("zip", list(range(1, 18))), "1–16")
        self.assertFalse(self.upstream.calls)
        with patch.object(file_jobs, "GROUP_MAX_BYTES", 16):
            self.assert_error(self.job("zip", [1, 2, 3]), "total input limit")
            self.run = self.group_run()  # the failed job used up this run's budget
            self.assert_error(self.job("zip", [1]), "output limit")
        self.assertFalse(self.run.effects)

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
        self.assertNotIn("topic_id", self.upstream.calls[-1][1])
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

    def test_protected_group_reports_telegram_content_protection(self):
        self.run = self.group_run()
        self.upstream.answers["download_media"] = "Saving media from this Telegram chat is restricted."
        self.assert_error(self.job("zip", [1]), "Telegram content protection prevents saving media from this chat")
        self.assertEqual([name for name, _ in self.upstream.calls],
                         ["get_message_context", "get_message_context", "get_media_info", "download_media"])
        self.assertFalse(self.run.effects)

    def test_group_member_may_use_only_the_requests_own_replied_album_and_own_messages(self):
        self.run = self.group_run(group_requests={81: None})
        self.meta = {81: {"sender_id": 7, "reply_to": 70, "grouped_id": 5},   # the request, in album 5
                     70: {"sender_id": 8, "grouped_id": 6},                    # what it replies to, album 6
                     71: {"sender_id": 8, "grouped_id": 6}, 72: {"sender_id": 9, "grouped_id": 5},
                     73: {"sender_id": 7}, 74: {"sender_id": 9}, 75: {"sender_id": 9, "grouped_id": 99}}
        for mid in (81, 70, 71, 72, 73, 74, 75):
            self.docs[mid] = (".jpg", b"x", None)
        self.assertFalse(self.job("zip", [81, 70, 71, 72, 73])["isError"])
        self.run = self.group_run(group_requests={81: None})
        for mid in (74, 75):
            with self.subTest(mid=mid):
                self.upstream.calls.clear()
                self.assert_error(self.job("pdf" if mid == 75 else "zip", [mid]), "not part of this request")
                self.assertNotIn("download_media", [name for name, _ in self.upstream.calls])
        self.meta[81]["sender_id"] = 100  # the owner's request: any message of the group
        self.run = self.group_run(group_requests={81: None})
        self.assertFalse(self.job("zip", [74])["isError"])

    def test_group_request_that_cannot_be_verified_is_refused(self):
        self.run = self.group_run(group_requests={81: None})
        self.meta = {81: {"sender_id": None}}
        self.assert_error(self.job("zip", [1]), "Could not verify the request")
        self.assertNotIn("download_media", [name for name, _ in self.upstream.calls])

    def test_group_run_has_two_jobs_a_shared_byte_budget_and_no_repeats(self):
        self.run = self.group_run()
        self.assertFalse(self.job("zip", [1])["isError"])
        self.assert_error(self.job("zip", [1]), "already run")
        self.assertFalse(self.job("zip", [2])["isError"])
        self.assert_error(self.job("zip", [3]), "At most 2")
        self.run = self.group_run()
        self.docs[1] = self.docs[2] = (".jpg", b"x" * 600, None)
        with patch.object(file_jobs, "GROUP_MAX_BYTES", 1000):  # 600 + 600 bytes > 1000 across two jobs
            self.assertFalse(self.job("zip", [1])["isError"])
            self.assert_error(self.job("zip", [2]), "total input limit")

    def test_group_refuses_a_declared_oversize_document_before_downloading_it(self):
        self.run = self.group_run()
        real = ("MessageMediaDocument(nopremium=False, spoiler=False, video=True, round=False, voice=False, "
                "document=Document(id=5210696830798575453, access_hash=8613029911249491812, "
                "file_reference=b'\\x05\\x00(\\xb6)k\\x10[', "
                "date=datetime.datetime(2026, 11, 28, 8, 24, 20, tzinfo=datetime.timezone.utc), "
                "mime_type='video/mp4', size=11207018, dc_id=2, attributes=[DocumentAttributeVideo(duration=32.0, "
                "w=720, h=1280)], thumbs=[PhotoStrippedSize(type='i', bytes=b'\\x01'), "
                "PhotoSize(type='m', w=180, h=320, size=12345)], video_thumbs=[]), ttl_seconds=None)")
        self.upstream.answers["get_media_info"] = real  # copied from the live server (get_media_info)
        self.assertEqual(file_jobs.declared_size(self.upstream, GROUP, 1, time.monotonic() + 5), 11207018)
        with patch.object(file_jobs, "GROUP_MAX_BYTES", 10_000_000):
            self.assert_error(self.job("zip", [1]), "total input limit")
        self.assertNotIn("download_media", [name for name, _ in self.upstream.calls])
        self.run = self.group_run()
        self.upstream.answers["get_media_info"] = "MessageMediaDocument(document=Document(id=1, size=?))"
        self.assert_error(self.job("zip", [1]), "Could not check the size")
        self.upstream.answers["get_media_info"] = "MessageMediaPhoto(photo=Photo(id=1), ttl_seconds=None)"
        self.assertIsNone(file_jobs.declared_size(self.upstream, GROUP, 1, time.monotonic() + 5))

    def test_mixed_run_gets_the_strictest_rights_whatever_request_id_the_model_names(self):
        self.meta = {81: {"sender_id": 100}, 82: {"sender_id": 7}, 74: {"sender_id": 9}, 73: {"sender_id": 7}}
        for mid in (73, 74, 82):
            self.docs[mid] = (".jpg", b"x", None)
        for request_id in (81, 82):
            with self.subTest(request_id=request_id):
                self.run = self.group_run(group_requests={81: None, 82: None})
                self.assert_error(self.job("zip", [74], request_id=request_id), "not part of this request")
        self.run = self.group_run(group_requests={81: None, 82: None})
        self.assertFalse(self.job("zip", [82, 73], request_id=81)["isError"])

    def test_channel_or_anonymous_sender_gets_no_own_messages_rule(self):
        self.meta = {81: {"sender_id": GROUP}, 74: {"sender_id": GROUP}}
        self.docs[74] = (".jpg", b"x", None)
        self.run = self.group_run()
        self.assert_error(self.job("zip", [74]), "not part of this request")
        self.docs[81] = (".jpg", b"x", None)
        self.run = self.group_run()
        self.assertFalse(self.job("zip", [81])["isError"])  # the request's own attachment still works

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
