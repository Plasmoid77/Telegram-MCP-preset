"""Local speech-to-text for telegram-mcp: a thin OpenAI-compatible /v1/audio/transcriptions
endpoint over onnx-asr (https://github.com/istupakov/onnx-asr, MIT).

Any onnx-asr model works (ASR_MODEL): GigaAM v2/v3/v4 (default gigaam-v4-e2e-rnnt, Russian and
English with punctuation), Parakeet, Canary, Whisper, Vosk, T-one, or a Hugging Face repo in
onnx-asr format. Audio of any format and length: ffmpeg decodes it to 16 kHz mono, onnx-asr's
Silero VAD cuts long recordings at pauses into chunks of up to 20 s (models take ~20-30 s per pass).

telegram-mcp's `openai` transcription engine posts the voice note here (multipart: file,
model, response_format, language) and reads {"text": ...}. The model is loaded on the first
request and unloaded after ASR_IDLE_UNLOAD seconds without requests.

Part of Telegram-MCP-preset: https://github.com/Plasmoid77/telegram-mcp-preset
"""
import gc, json, os, subprocess, sys, tempfile, threading, time
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("ASR_HOST", "127.0.0.1")
PORT = int(os.environ.get("ASR_PORT", "5093"))
MODEL = os.environ.get("ASR_MODEL", "gigaam-v4-e2e-rnnt")
QUANT = os.environ.get("ASR_QUANTIZATION", "") or None   # "" = full precision, or "int8"
THREADS = int(os.environ.get("ASR_THREADS", "4"))
IDLE_UNLOAD = int(os.environ.get("ASR_IDLE_UNLOAD", "600"))
MAX_BYTES = int(float(os.environ.get("ASR_MAX_MB", "25")) * 1048576)
MAX_SECONDS = int(os.environ.get("ASR_MAX_SECONDS", "600"))  # longer audio is cut (bounds RAM/CPU)
DECODE_TIMEOUT = 120
READ_TIMEOUT = 30        # s to receive a request body
QUEUE = 6                # requests read and waiting at once (telegram-mcp prefetches up to 5)
# ffmpeg may only read the uploaded file itself, as one of the containers voice and video notes
# come in: no other protocols (no reading other files or URLs through playlists and the like).
FFMPEG_INPUT = ["-protocol_whitelist", "file",
                "-format_whitelist", "ogg,matroska,webm,mov,mp4,m4a,3gp,mp3,wav,flac,aac"]
SHORT_S = 20.0           # up to this length the model takes the audio in one pass
# Longer audio: VAD speech pieces are merged across pauses into chunks of up to CHUNK_S (cut at a
# pause), so the model sees whole sentences; onnx-asr's default cuts at every 0.1 s pause, and each
# piece then came back as its own capitalised "sentence". Timestamps (view_video's timeline) use
# shorter chunks so phrases stay close to the frames they belong to.
CHUNK_S, TIMELINE_CHUNK_S = 20, 10
MERGE_PAUSE_MS = 3000    # a longer silence always ends a chunk
SR = 16000

_lock = threading.Lock()  # one decode + recognition at a time (CPU and RAM bound)
_queue = threading.BoundedSemaphore(QUEUE)  # bounds bodies held in memory while waiting
_state = {"asr": None, "vad": None, "last": 0.0}


def log(*a):
    print(time.strftime("%F %T"), *a, file=sys.stderr, flush=True)


def _models():
    if _state["asr"] is None:
        import onnxruntime as ort, onnx_asr
        so = ort.SessionOptions()
        so.intra_op_num_threads = THREADS
        so.inter_op_num_threads = 1
        t0 = time.time()
        asr = onnx_asr.load_model(MODEL, quantization=QUANT, sess_options=so)
        vad = onnx_asr.load_vad("silero", sess_options=so)
        _state["asr"], _state["vad"] = asr, vad  # publish only when both loaded
        log(f"loaded {MODEL} ({QUANT or 'full precision'}) in {time.time() - t0:.1f}s")
    _state["last"] = time.monotonic()
    return _state["asr"], _state["vad"]


def _unloader():
    while True:
        time.sleep(30)
        with _lock:
            if _state["asr"] is not None and time.monotonic() - _state["last"] > IDLE_UNLOAD:
                _state["asr"] = _state["vad"] = None
                gc.collect()
                log("model unloaded (idle)")


class NoAudio(ValueError):
    """ffmpeg produced no samples: not audio, or no audio track."""


def decode(data):
    """Any audio ffmpeg understands -> 16 kHz mono float32 array, at most MAX_SECONDS long.

    The input goes through a temporary file, not a pipe: a Telegram video note is an mp4 with
    its index (moov) at the end, which ffmpeg cannot reach on a pipe and then outputs nothing.
    """
    import numpy as np
    with tempfile.NamedTemporaryFile(prefix="asr-", suffix=".bin") as f:
        f.write(data)
        f.flush()
        raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", *FFMPEG_INPUT, "-i", f.name, "-vn",
                              "-t", str(MAX_SECONDS), "-f", "s16le", "-ac", "1", "-ar", str(SR), "pipe:1"],
                             capture_output=True, check=True, timeout=DECODE_TIMEOUT).stdout
    if len(raw) < 2:
        raise NoAudio("no audio decoded")
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe(data, language=None, timestamps=False):
    """(text, seconds, [(start, end, text)]). timestamps: cut even short audio at pauses."""
    kw = {"language": language} if language and "whisper" in MODEL.lower() else {}
    with _lock:
        wav = decode(data)
        asr, vad = _models()
        dur = len(wav) / SR
        if len(wav) <= SHORT_S * SR and not timestamps:
            text = asr.recognize(wav, sample_rate=SR, **kw).strip()
            segments = [(0.0, dur, text)] if text else []
        else:  # VAD cuts at pauses: each piece keeps its place in the recording
            chunked = asr.with_vad(vad, max_speech_duration_s=TIMELINE_CHUNK_S if timestamps else CHUNK_S,
                                   min_silence_duration_ms=MERGE_PAUSE_MS)
            segments = [(s.start, s.end, s.text.strip())
                        for s in chunked.recognize(wav, sample_rate=SR, **kw) if s.text.strip()]
            text = " ".join(t for _, _, t in segments)
        _state["last"] = time.monotonic()
    return text, dur, segments


class Handler(BaseHTTPRequestHandler):
    server_version = "asr-server/1"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def do_GET(self):
        if self.path.rstrip("/") in ("/health", "/v1/models"):
            return self._json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}],
                                    "loaded": _state["asr"] is not None})
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        if self.path.rstrip("/") != "/v1/audio/transcriptions":
            return self._json(404, {"error": {"message": "not found"}})
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_BYTES + 65536:
            return self._json(413, {"error": {"message": f"body must be 1..{MAX_BYTES} bytes"}})
        if not _queue.acquire(timeout=DECODE_TIMEOUT):
            return self._json(503, {"error": {"message": "busy, try again"}})
        try:
            self._transcription(size)
        finally:
            _queue.release()

    def _transcription(self, size):
        self.connection.settimeout(READ_TIMEOUT)
        try:
            body = self.rfile.read(size)
        except TimeoutError:
            return self._json(408, {"error": {"message": "request body too slow"}})
        if len(body) != size:
            return self._json(400, {"error": {"message": "incomplete body"}})
        msg = BytesParser(policy=HTTP).parsebytes(
            b"Content-Type: " + self.headers.get("Content-Type", "").encode() + b"\r\n\r\n" + body)
        parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()} \
            if msg.is_multipart() else {}
        field = lambda k, d="": parts[k].get_content().strip() if k in parts else d
        if "file" not in parts:
            return self._json(400, {"error": {"message": "multipart field 'file' is required"}})
        fmt = field("response_format", "json")
        t0 = time.time()
        try:
            text, dur, segments = transcribe(parts["file"].get_payload(decode=True), field("language") or None,
                                             timestamps=fmt == "verbose_json")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, NoAudio):
            return self._json(400, {"error": {"message": "could not decode audio"}})
        except Exception as e:  # keep serving
            log(f"error: {e!r}")
            return self._json(500, {"error": {"message": str(e)}})
        log(f"{dur:.1f}s audio -> {len(text)} chars in {time.time() - t0:.1f}s")
        if fmt == "text":
            return self._send(200, text.encode(), "text/plain; charset=utf-8")
        out = {"text": text}
        if fmt == "verbose_json":
            out.update(duration=dur, language=field("language") or None,
                       segments=[{"id": i, "start": round(a, 2), "end": round(b, 2), "text": t}
                                 for i, (a, b, t) in enumerate(segments)])
        self._json(200, out)

    def log_message(self, *a):  # requests are logged in do_POST
        pass


if __name__ == "__main__":
    threading.Thread(target=_unloader, daemon=True).start()
    log(f"asr-server on http://{HOST}:{PORT}/v1 model={MODEL} quantization={QUANT} threads={THREADS}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
