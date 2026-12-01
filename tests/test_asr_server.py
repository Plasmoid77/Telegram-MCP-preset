"""HTTP layer of asr/asr_server.py (OpenAI-compatible /v1/audio/transcriptions).

Recognition is stubbed, so neither onnx-asr nor a model is needed.
Run: python3 -m unittest discover -s tests -v
"""
import importlib.util, json, shutil, subprocess, tempfile, threading, unittest, urllib.error, urllib.request, uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "asr_server", Path(__file__).resolve().parent.parent / "asr" / "asr_server.py")
asr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(asr)


def multipart(fields):
    """fields: name -> str | (filename, bytes, mime). Returns (body, content_type)."""
    b = uuid.uuid4().hex
    out = []
    for name, v in fields.items():
        if isinstance(v, tuple):
            fn, data, mime = v
            out.append(f'--{b}\r\nContent-Disposition: form-data; name="{name}"; filename="{fn}"\r\n'
                       f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
        else:
            out.append(f'--{b}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{v}\r\n'.encode())
    out.append(f"--{b}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={b}"


class AsrHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calls = []

        def fake(data, language=None, timestamps=False):
            cls.calls.append((data, language, timestamps))
            return "Привет, мир. Пока.", 3.5, [(0.0, 1.2, "Привет, мир."), (1.5, 3.5, "Пока.")]

        cls.real_transcribe, asr.transcribe = asr.transcribe, fake
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), asr.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        asr.transcribe = cls.real_transcribe

    def post(self, fields, path="/v1/audio/transcriptions"):
        body, ctype = multipart(fields)
        req = urllib.request.Request(self.url + path, body, {"Content-Type": ctype}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers.get("Content-Type"), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type"), e.read().decode()

    def test_json_like_telegram_mcp_sends_it(self):
        voice = b"OggS\x00fake-opus-bytes\r\n--not-a-boundary"
        code, ctype, body = self.post({"model": "gigaam-v4-e2e-rnnt", "response_format": "json",
                                       "language": "ru", "file": ("voice.ogg", voice, "audio/ogg")})
        self.assertEqual(code, 200)
        self.assertIn("application/json", ctype)
        self.assertEqual(json.loads(body), {"text": "Привет, мир. Пока."})
        self.assertEqual(self.calls[-1], (voice, "ru", False))

    def test_text_and_verbose_json(self):
        f = ("v.ogg", b"x", "audio/ogg")
        code, ctype, body = self.post({"file": f, "response_format": "text"})
        self.assertEqual((code, body), (200, "Привет, мир. Пока."))
        self.assertIn("text/plain", ctype)
        code, _, body = self.post({"file": f, "response_format": "verbose_json"})
        self.assertEqual(json.loads(body)["duration"], 3.5)

    def test_verbose_json_segments_keep_their_times(self):
        """view_video puts speech on the video's clock from these segments."""
        code, _, body = self.post({"file": ("v.ogg", b"x", "audio/ogg"), "response_format": "verbose_json"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["segments"], [
            {"id": 0, "start": 0.0, "end": 1.2, "text": "Привет, мир."},
            {"id": 1, "start": 1.5, "end": 3.5, "text": "Пока."}])
        self.assertTrue(self.calls[-1][2], "verbose_json asks for pause-cut segments")

    def test_errors(self):
        code, _, body = self.post({"model": "x"})
        self.assertEqual(code, 400)
        self.assertIn("file", json.loads(body)["error"]["message"])
        code, _, _ = self.post({"file": ("v.ogg", b"x", "audio/ogg")}, path="/v1/other")
        self.assertEqual(code, 404)

    def test_health(self):
        with urllib.request.urlopen(self.url + "/health") as r:
            d = json.loads(r.read())
        self.assertEqual(d["data"][0]["id"], asr.MODEL)


class Chunking(unittest.TestCase):
    """Long audio reaches the model in chunks merged across pauses, not one piece per pause."""

    def setUp(self):
        self.seen = []
        test = self

        class Seg:
            def __init__(self, a, b, t):
                self.start, self.end, self.text = a, b, t

        class Chunked:
            def recognize(self, wav, sample_rate, **kw):
                return [Seg(0.0, 19.0, " Первая фраза, вторая. "), Seg(20.0, 30.0, " ")]

        class Asr:
            def recognize(self, wav, sample_rate, **kw):
                test.seen.append("whole")
                return " Коротко. "

            def with_vad(self, vad, **opts):
                test.seen.append(opts)
                return Chunked()

        self.saved = asr.decode, asr._models
        asr.decode = lambda data: [0.0] * int(float(data) * asr.SR)
        asr._models = lambda: (Asr(), object())

    def tearDown(self):
        asr.decode, asr._models = self.saved

    def test_short_audio_in_one_pass(self):
        self.assertEqual(asr.transcribe(b"5"), ("Коротко.", 5.0, [(0.0, 5.0, "Коротко.")]))
        self.assertEqual(self.seen, ["whole"])

    def test_long_audio_chunks_up_to_20s_and_drops_empty_ones(self):
        text, dur, segments = asr.transcribe(b"30")
        self.assertEqual((text, dur, segments), ("Первая фраза, вторая.", 30.0, [(0.0, 19.0, "Первая фраза, вторая.")]))
        self.assertEqual(self.seen, [{"max_speech_duration_s": 20, "min_silence_duration_ms": 3000}])

    def test_timeline_uses_shorter_chunks(self):
        asr.transcribe(b"5", timestamps=True)
        self.assertEqual(self.seen, [{"max_speech_duration_s": 10, "min_silence_duration_ms": 3000}])


@unittest.skipUnless(shutil.which("ffmpeg") and importlib.util.find_spec("numpy"), "needs ffmpeg and numpy")
class Decode(unittest.TestCase):
    """Real ffmpeg on generated media; the model is not involved."""

    def make(self, *args):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "x.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", *args, str(out)], check=True)
            return out.read_bytes()

    def test_video_note_with_index_at_the_end(self):
        """Telegram video notes: mp4 with moov after mdat, which a pipe cannot seek to."""
        data = self.make("-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-f", "lavfi",
                         "-i", "testsrc2=size=320x320:rate=30:duration=4", "-c:a", "aac",
                         "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", "-shortest")
        self.assertGreater(data.find(b"moov"), data.find(b"mdat"), "fixture: index at the end")
        piped = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "quiet", "-i", "pipe:0", "-vn",
                                "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
                               input=data, capture_output=True).stdout
        self.assertEqual(piped, b"", "fixture: too big for ffmpeg to reach the index on a pipe")
        self.assertAlmostEqual(len(asr.decode(data)) / asr.SR, 4.0, delta=0.2)

    def test_voice_note_ogg_opus(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "v.ogg"
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                            "sine=frequency=300:duration=2", "-c:a", "libopus", str(out)], check=True)
            data = out.read_bytes()
        self.assertAlmostEqual(len(asr.decode(data)) / asr.SR, 2.0, delta=0.2)

    def test_upload_cannot_make_ffmpeg_read_other_files(self):
        """A playlist naming another file on disk must not be followed (control: it works unrestricted)."""
        with tempfile.TemporaryDirectory() as d:
            secret = Path(d) / "secret.wav"
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                            "sine=frequency=500:duration=1", str(secret)], check=True)
            playlist = f"ffconcat version 1.0\nfile '{secret}'\n".encode()
            lst = Path(d) / "x.bin"
            lst.write_bytes(playlist)
            control = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "quiet", "-safe", "0", "-i", str(lst),
                                      "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"], capture_output=True).stdout
            self.assertGreater(len(control), 1000, "control: unrestricted ffmpeg follows the playlist")
        with self.assertRaises((asr.NoAudio, subprocess.CalledProcessError)):
            asr.decode(playlist)

    def test_video_without_sound_is_a_decode_error(self):
        data = self.make("-f", "lavfi", "-i", "color=size=64x64:duration=1", "-c:v", "libx264")
        with self.assertRaises((asr.NoAudio, subprocess.CalledProcessError)):
            asr.decode(data)


if __name__ == "__main__":
    unittest.main()
