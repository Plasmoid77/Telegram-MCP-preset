"""Local, bounded media jobs. Paths and ffmpeg arguments stay in the broker."""
import json
import re
import resource
import shutil
import stat
import struct
import subprocess
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

TOOL = "process_media"
UPSTREAM_TOOLS = {"get_message_context", "download_media", "send_file"}
MAX_FILES = 32
MAX_BYTES = 100 * 1024**2
GROUP_MAX_FILES = 16
GROUP_MAX_BYTES = 50 * 1024**2  # per request (run), across its jobs
GROUP_MAX_JOBS = 2
JOB_SECONDS = 120
DOWNLOAD_SECONDS = 25
SEND_SECONDS = 60
CONVERT_SECONDS = 20
LATE_DOWNLOAD_SECONDS = 185  # preset's upstream server timeout (180 s) plus margin
STALE_JOB_SECONDS = 3600
JOB_PREFIX = ".agent-media-"
FFMPEG_ADDRESS_SPACE = 1024**3
FFMPEG_MAX_STREAMS = 32
MAX_CAPTION = 500
MIN_SIDE, MAX_SIDE, PDF_SIDE = 16, 4096, 2400
MAX_PIXELS = 40_000_000
MAX_MESSAGE_ID = 2**31 - 1
IMAGE_ENCODERS = {
    "jpg": ["-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "3"],
    "png": ["-c:v", "png", "-pix_fmt", "rgba"],
    "webp": ["-c:v", "libwebp", "-quality", "85"],
}
OUTPUTS = {"zip": "media.zip", "pdf": "images.pdf", "mp3": "audio.mp3",
           **{fmt: f"image.{fmt}" for fmt in IMAGE_ENCODERS}}
AUDIO_FORMATS = "ogg,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,wav,flac,aac"


class FileJobError(Exception):
    """An error safe to return to the model, without upstream text or local paths."""


def remaining(deadline, cap=JOB_SECONDS):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise FileJobError("Media job timed out.")
    return min(seconds, cap)


def validate(args, *, max_files):
    if not isinstance(args, dict) or set(args) - {"format", "message_ids", "caption", "max_side"}:
        raise FileJobError("Invalid media job arguments.")
    fmt, ids = args.get("format"), args.get("message_ids")
    if not isinstance(fmt, str) or fmt not in OUTPUTS:
        raise FileJobError("Choose zip, pdf, jpg, png, webp or mp3.")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= max_files
            or any(type(mid) is not int or not 1 <= mid <= MAX_MESSAGE_ID for mid in ids)
            or len(set(ids)) != len(ids)):
        raise FileJobError(f"Provide 1–{max_files} distinct positive Telegram message IDs in order.")
    if fmt not in ("zip", "pdf") and len(ids) != 1:
        raise FileJobError("This conversion takes exactly one message ID.")
    if "max_side" in args:
        side = args["max_side"]
        if fmt not in IMAGE_ENCODERS or type(side) is not int or not MIN_SIDE <= side <= MAX_SIDE:
            raise FileJobError(f"max_side is only for jpg/png/webp and must be {MIN_SIDE}–{MAX_SIDE} pixels.")
    caption = args.get("caption", f"{fmt.upper()} · {len(ids)}")
    if (not isinstance(caption, str) or len(caption) > MAX_CAPTION
            or any(ord(c) < 32 and c not in "\n\t" or 0xD800 <= ord(c) <= 0xDFFF for c in caption)):
        raise FileJobError(f"Provide a plain-text caption up to {MAX_CAPTION} characters.")
    return fmt, ids, caption, args.get("max_side", MAX_SIDE)


def result_text(result):
    if result.get("isError"):
        return ""
    return "".join(block["text"] for block in result.get("content") or []
                   if isinstance(block, dict) and isinstance(block.get("text"), str))


def call_deadline(deadline, cap):
    remaining(deadline)
    return min(deadline, time.monotonic() + cap)


def message_row(upstream, chat, mid, deadline):
    """The upstream's own view of one message (sender_id, reply_to, grouped_id, rich_media), or None."""
    try:
        reply = upstream.tool_result("get_message_context", {"chat_id": chat, "message_id": mid,
                                     "context_size": 0}, deadline=call_deadline(deadline, DOWNLOAD_SECONDS))
        data = json.loads(result_text(reply))
    except (OSError, ValueError, RuntimeError):
        return None
    rows = data.get("results") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and type(row.get("id")) is int and row["id"] == mid:
            return row
    return None


def declared_size(upstream, chat, mid, deadline):
    """A document's size as Telegram reports it before any download, or None when unknown."""
    try:
        reply = upstream.tool_result("get_media_info", {"chat_id": chat, "message_id": mid},
                                     deadline=call_deadline(deadline, DOWNLOAD_SECONDS))
    except (OSError, ValueError, RuntimeError):
        return None
    info = result_text(reply)
    if not info.startswith("MessageMediaDocument("):
        return None  # photos and the like: small, checked after the download
    # Telethon's repr: ...document=Document(id=.., file_reference=b'..', date=datetime.datetime(..),
    # mime_type='video/mp4', size=11207018, dc_id=.. - the size right after mime_type is the file's.
    match = re.search(r"\bdocument=Document\(.*?\bmime_type=(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"), size=(\d+)",
                      info, re.S)
    if not match:
        raise FileJobError(f"Could not check the size of the document in message {mid}.")
    return int(match.group(1))


def check_attachments(upstream, chat, mid, deadline):
    try:
        reply = upstream.tool_result("get_message_context", {"chat_id": chat, "message_id": mid,
                                     "context_size": 0}, deadline=call_deadline(deadline, DOWNLOAD_SECONDS))
        data = json.loads(result_text(reply))
    except (OSError, ValueError, RuntimeError):
        data = None
    rows = data.get("results") if isinstance(data, dict) else None
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and type(row.get("id")) is int and row["id"] == mid:
                media = row.get("rich_media", [])
                if isinstance(media, list):
                    if len(media) > 1:
                        raise FileJobError(f"Message {mid} is a rich post with multiple embedded attachments.")
                    return row
    raise FileJobError(f"Could not verify attachments for message {mid}.")


def download(upstream, chat, mid, requested, deadline):
    try:
        result = upstream.tool_result("download_media", {"chat_id": chat, "message_id": mid,
                                      "file_path": str(requested), "include_metadata": True},
                                      deadline=call_deadline(deadline, DOWNLOAD_SECONDS))
    except (OSError, ValueError, RuntimeError) as exc:
        # The stateless upstream may finish after disconnect, and its writable path
        # resolver creates missing parent directories. Sweep this exact path once more.
        cleanup = threading.Timer(LATE_DOWNLOAD_SECONDS, shutil.rmtree, args=(requested.parent,),
                                  kwargs={"ignore_errors": True})
        cleanup.daemon = True
        cleanup.start()
        action = "timed out" if isinstance(exc, TimeoutError) else "failed"
        raise FileJobError(f"Download {action} for message {mid}.") from None
    answer = result_text(result)
    try:
        data = json.loads(answer)
    except ValueError:
        reason = ""
        if answer.startswith("No media found"):
            reason = " No downloadable media."
        elif answer == "Saving media from this Telegram chat is restricted.":
            reason = " Telegram content protection prevents saving media from this chat."
        elif answer.startswith(("Saving ", "Message data is restricted")):
            reason = " Telegram restricts saving this media."
        elif answer.startswith("Media is too large"):
            reason = " The attachment exceeds the upstream size limit."
        raise FileJobError(f"Download failed for message {mid}.{reason}") from None
    if not isinstance(data, dict) or not isinstance(data.get("path"), str):
        raise FileJobError(f"Missing download metadata for message {mid}.")
    path = Path(data["path"])
    # Upstream may append one suffix to the requested stem. Never follow a returned symlink
    # or search the root to guess which file the server meant.
    if path.parent != requested.parent or path.stem != requested.name or path != path.resolve():
        raise FileJobError(f"Unexpected download path for message {mid}.")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or type(data.get("size_bytes")) is not int or info.st_size != data["size_bytes"]):
        raise FileJobError(f"Invalid downloaded file for message {mid}.")
    return path, info.st_size, data.get("original_filename")


def archive_name(index, path, original):
    # Flat entries, independent of platform. Prefixing makes even duplicate and reserved
    # Windows names safe and preserves the order when a ZIP viewer sorts by name.
    original = original if isinstance(original, str) else path.name
    basename = original.replace("\\", "/").rsplit("/", 1)[-1]
    stem, suffix = Path(basename).stem, Path(basename).suffix
    stem = re.sub(r"[^\w .-]", "_", stem).strip(" .")[:60].rstrip(" .") or "attachment"
    suffix = suffix if re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", suffix) else ""
    return f"{index:02d}-{stem}{suffix}"


def image_format(path):
    with path.open("rb") as f:
        header = f.read(12)
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg_pipe"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png_pipe"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "webp_pipe"
    if header.startswith(b"BM"):
        return "bmp_pipe"
    raise FileJobError("Expected a JPEG, PNG, WebP or BMP image.")


def limit_ffmpeg_memory():
    soft, _ = resource.getrlimit(resource.RLIMIT_AS)
    limit = FFMPEG_ADDRESS_SPACE if soft == resource.RLIM_INFINITY else min(soft, FFMPEG_ADDRESS_SPACE)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def convert(ffmpeg, source, output, fmt, side, deadline, max_bytes):
    if fmt == "mp3":
        global_flags = ["-abort_on", "empty_output"]
        demuxers, input_flags = AUDIO_FORMATS, []
        flags = ["-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "128k", "-ac", "2", "-f", "mp3"]
    else:
        global_flags = []
        demuxers = image_format(source)
        input_flags = ["-f", demuxers]
        scale = f"scale='min(iw,{side})':'min(ih,{side})':force_original_aspect_ratio=decrease,setsar=1"
        flags = ["-map", "0:v:0", "-frames:v", "1", "-vf", scale, *IMAGE_ENCODERS[fmt],
                 "-f", "image2", "-update", "1"]
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-n", *global_flags,
               "-max_alloc", str(128 * 1024**2), "-filter_threads", "1", "-threads", "1",
               "-max_pixels", str(MAX_PIXELS), "-protocol_whitelist", "file", "-format_whitelist", demuxers,
               "-max_streams", str(FFMPEG_MAX_STREAMS), "-probesize", "5000000", "-analyzeduration", "5000000",
               *input_flags, "-i", str(source), "-map_metadata", "-1", "-map_chapters", "-1",
               "-threads", "1", *flags, "-fs", str(max_bytes + 1), str(output)]
    try:
        subprocess.run(command, check=True, timeout=remaining(deadline, CONVERT_SECONDS),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       cwd=output.parent, env={"LANG": "C"}, preexec_fn=limit_ffmpeg_memory)
    except subprocess.TimeoutExpired:
        raise FileJobError("Media conversion timed out.") from None
    except subprocess.SubprocessError:
        raise FileJobError("Media conversion failed. Check the format, track and image dimensions.") from None
    check_output(output, max_bytes)


def check_output(path, max_bytes):
    size = path.stat().st_size
    if not size:
        raise FileJobError("Media processing produced an empty file.")
    if size > max_bytes:
        raise FileJobError(f"Result exceeds the {max_bytes // 1024**2} MiB output limit.")


def jpeg_dimensions(jpeg):
    # Only inspect a baseline JPEG emitted by our ffmpeg command. Skip length-prefixed
    # segments until SOF0, whose first fields are precision, height and width.
    offset = 2
    while offset + 9 <= len(jpeg) and jpeg[offset] == 0xFF:
        marker, size = struct.unpack_from(">BH", jpeg, offset + 1)
        if marker == 0xC0 and size >= 8:
            height, width = struct.unpack_from(">HH", jpeg, offset + 5)
            if 0 < width <= PDF_SIDE and 0 < height <= PDF_SIDE:
                return width, height
            break
        if marker == 0xDA or size < 2:  # start of compressed image data, or invalid segment
            break
        offset += size + 2
    raise FileJobError("Could not read the dimensions of the converted image.")


def make_pdf(output, inputs, ffmpeg, deadline, max_bytes):
    # A small image-only PDF: catalog, page tree, and three objects per page.
    # All PDF syntax is generated here. No source metadata or filenames are interpolated.
    with output.open("wb") as pdf:
        offsets = [0]

        def write_obj(body, stream=None):
            if pdf.tell() + len(body) + (len(stream) if stream is not None else 0) > max_bytes:
                raise FileJobError(f"Result exceeds the {max_bytes // 1024**2} MiB output limit.")
            number = len(offsets)
            offsets.append(pdf.tell())
            pdf.write(f"{number} 0 obj\n".encode("ascii"))
            pdf.write(body)
            if stream is not None:
                pdf.write(b"\nstream\n")
                pdf.write(stream)
                pdf.write(b"\nendstream")
            pdf.write(b"\nendobj\n")

        pdf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        write_obj(b"<< /Type /Catalog /Pages 2 0 R >>")
        kids = " ".join(f"{3 + i * 3} 0 R" for i in range(len(inputs)))
        write_obj(f"<< /Type /Pages /Count {len(inputs)} /Kids [{kids}] >>".encode("ascii"))
        scratch = output.with_name("page.jpg")
        for index, (source, _) in enumerate(inputs):
            convert(ffmpeg, source, scratch, "jpg", PDF_SIDE, deadline, max_bytes)
            jpeg = scratch.read_bytes()
            scratch.unlink()
            width, height = jpeg_dimensions(jpeg)
            page = 3 + index * 3
            factor = 842 / max(width, height)
            w, h = f"{width * factor:.3f}", f"{height * factor:.3f}"
            write_obj((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] "
                       f"/Resources << /XObject << /Im {page + 1} 0 R >> >> /Contents {page + 2} 0 R >>").encode("ascii"))
            write_obj((f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
                       f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpeg)} >>"
                       ).encode("ascii"), jpeg)
            commands = f"q\n{w} 0 0 {h} 0 0 cm\n/Im Do\nQ\n".encode("ascii")
            write_obj(f"<< /Length {len(commands)} >>".encode("ascii"), commands)
        xref = pdf.tell()
        pdf.write(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
        for offset in offsets[1:]:
            pdf.write(f"{offset:010d} 00000 n \n".encode("ascii"))
        pdf.write(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))


def sweep_stale_jobs(root):
    cutoff = time.time() - STALE_JOB_SECONDS
    for path in root.glob(f"{JOB_PREFIX}*"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff:
            shutil.rmtree(path, ignore_errors=True)


def process(upstream, root, chat, job, on_send, *, max_bytes, destination=None, allow=None, input_budget=None,
            usage=None):
    """allow(row): may this message be used (group requests by non-owners); input_budget: bytes left
    for this run's jobs (groups), checked before each download when the size is declared; usage["bytes"]
    grows with every downloaded byte, also when the job fails later."""
    fmt, ids, caption, side = job
    ffmpeg = shutil.which("ffmpeg") if fmt != "zip" else None
    if fmt != "zip" and not ffmpeg:
        raise FileJobError("Install ffmpeg to convert media or make a PDF.")
    deadline = time.monotonic() + JOB_SECONDS
    root = Path(root).expanduser().resolve(strict=True)
    sweep_stale_jobs(root)
    with TemporaryDirectory(prefix=JOB_PREFIX, dir=root) as tmp:
        directory = Path(tmp)
        inputs, total = [], 0
        limit = max_bytes if input_budget is None else min(max_bytes, input_budget)
        for index, mid in enumerate(ids, 1):
            row = check_attachments(upstream, chat, mid, deadline)
            if allow is not None and not allow(row):
                raise FileJobError(f"Message {mid} is not part of this request: in a group only the request's own "
                                   "attachments, the message it replies to, their albums and the requester's own "
                                   "messages can be used.")
            declared = declared_size(upstream, chat, mid, deadline) if input_budget is not None else None
            if declared is not None and total + declared > limit:
                raise FileJobError(f"Attachments exceed the {limit // 1024**2} MiB total input limit.")
            path, size, original = download(upstream, chat, mid, directory / f"input-{index:02d}", deadline)
            total += size
            if usage is not None:
                usage["bytes"] = usage.get("bytes", 0) + size
            if total > limit:
                raise FileJobError(f"Attachments exceed the {limit // 1024**2} MiB total input limit.")
            inputs.append((path, archive_name(index, path, original)))

        output = directory / OUTPUTS[fmt]
        if fmt == "zip":
            with ZipFile(output, "w") as archive:
                for path, name in inputs:
                    remaining(deadline)
                    archive.write(path, name)  # preserve bytes, avoid recompressing media or extracting anything
        elif fmt == "pdf":
            make_pdf(output, inputs, ffmpeg, deadline, max_bytes)
        else:
            convert(ffmpeg, inputs[0][0], output, fmt, side, deadline, max_bytes)
        check_output(output, max_bytes)

        send_args = {"chat_id": chat, "file_path": str(output), "caption": caption,
                     "force_document": True, "parse_mode": "plain"}
        if destination is not None:
            send_args["topic_id"] = destination  # upstream forwards this as Telethon's reply_to
        send_deadline = call_deadline(deadline, SEND_SECONDS)
        on_send()  # upstream might deliver even if the connection drops before confirmation
        try:
            answer = result_text(upstream.tool_result("send_file", send_args, deadline=send_deadline))
        except (OSError, ValueError, RuntimeError):
            answer = ""
        lines = answer.splitlines()
        if (len(lines) != 2 or lines[0] != f"File sent to chat {chat} from {output}."
                or not re.fullmatch(r"MessageIDs: \[[ \t]*[1-9][0-9]*[ \t]*\]", lines[1])):
            raise FileJobError("File delivery was not confirmed. Check the chat before retrying.")
        return f"Sent {output.name} to this chat ({len(ids)} attachment{'s' if len(ids) != 1 else ''})."
