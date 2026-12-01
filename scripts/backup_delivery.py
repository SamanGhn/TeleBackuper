import http.client
import json
import mimetypes
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from backup_core import BackupError, Busy, CHAT, TOKEN, local_time, next_run, runner_command, source_path


MAX_CAPTION = 1024
MAX_DOCUMENT = 50_000_000


def caption_fits(text):
    return len(text.encode("utf-16-le")) <= MAX_CAPTION * 2


def caption_for(name, profile, timestamp, manifest):
    header = (f"Backup · {name}\n"
              f"Created: {local_time(timestamp)}\n"
              f"Schedule: every {profile['hours']} hour(s)\n\n"
              f"Paths ({len(profile['paths'])})")
    lines = [f"• {path}" for path in profile["paths"]]
    full = "\n".join([header, *lines])
    if caption_fits(full):
        return full, False

    note = f"… Full path list: {manifest} (inside ZIP)"
    preview = header
    for line in lines:
        if not caption_fits(f"{preview}\n{line}\n{note}"):
            break
        preview += "\n" + line
    return f"{preview}\n{note}", True


def create_archive(store, archive_path, name, profile, timestamp):
    seen = set()

    def add(archive, path):
        if path in seen or store.excluded(path):
            return
        seen.add(path)
        member = path.relative_to(path.anchor).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            link = ZipInfo(member)
            link.create_system = 3
            link.external_attr = mode << 16
            archive.writestr(link, os.fsencode(os.readlink(path)))
        elif stat.S_ISDIR(mode):
            if member != ".":
                archive.write(path, member)
            for child in path.iterdir():
                add(archive, child)
        elif stat.S_ISREG(mode):
            archive.write(path, member)
        elif not stat.S_ISSOCK(mode):
            raise BackupError(f"Unsupported file type: {path}")

    with ZipFile(archive_path, "w", ZIP_DEFLATED, strict_timestamps=False) as archive:
        for value in profile["paths"]:
            path = source_path(value)
            if store.excluded(path):
                raise BackupError(f"Cannot back up TeleBackuper's own data directory: {path}")
            add(archive, path)
        members = set(archive.namelist())
        if not members:
            raise BackupError("No files or directories were added to the ZIP.")
        manifest = "TELEBACKUPER-PATHS.txt"
        while manifest in members or manifest + "/" in members:
            manifest = "_" + manifest
        caption, needs_manifest = caption_for(name, profile, timestamp, manifest)
        if needs_manifest:
            archive.writestr(manifest, "\n".join(profile["paths"]) + "\n")
    return caption


def send_document(path, token, chat, caption):
    if not TOKEN.fullmatch(token) or not CHAT.fullmatch(chat):
        raise BackupError("Invalid Telegram bot token or chat ID.")
    size = path.stat().st_size
    if size > MAX_DOCUMENT:
        raise BackupError(f"File is {size:,} bytes. Telegram's upload limit is 50 MB.")

    boundary = uuid.uuid4().hex
    filename = path.name.replace("\r", "").replace("\n", "").replace('"', "'")
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat}\r\n',
        f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n',
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
        f'Content-Type: {mime}\r\n\r\n',
    ]
    prefix = "".join(parts).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")

    def body(file):
        yield prefix
        yield from iter(lambda: file.read(64 * 1024), b"")
        yield suffix

    try:
        with path.open("rb") as file:
            request = Request(
                f"https://api.telegram.org/bot{token}/sendDocument", data=body(file), method="POST",
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                         "Content-Length": str(len(prefix) + size + len(suffix))},
            )
            try:
                response = urlopen(request, timeout=120)
            except HTTPError as error:
                response = error
            with response:
                status = response.getcode()
                try:
                    result = json.loads(response.read(1024 * 1024))
                except (ValueError, UnicodeError):
                    raise BackupError(f"Invalid Telegram response (HTTP {status}).") from None
        if status != 200 or not isinstance(result, dict) or result.get("ok") is not True:
            description = result.get("description", "Upload rejected") if isinstance(result, dict) else "Upload rejected"
            message = str(description).replace(token, "[redacted]")
            raise BackupError(f"Telegram HTTP {status}: {message!r}")
    except URLError as error:
        raise BackupError(f"Telegram connection failed ({type(error.reason).__name__}).") from None
    except (OSError, http.client.HTTPException) as error:
        raise BackupError(f"Telegram connection failed ({type(error).__name__}).") from None


def run_backup(store, name, scheduled=False):
    try:
        with store.job_lock(name):
            with store.state_lock():
                profile = store.load(name)
                if not profile["enabled"]:
                    if not scheduled:
                        print(f"'{name}' is disabled.")
                    return 0
                timestamp = time.time()
                if scheduled:
                    if profile["next_run"] > timestamp:
                        return 0
                    profile["next_run"] = next_run(profile["hours"])
                    store.save(name, profile)

            def report(message):
                store.log(name, message)
                if not scheduled:
                    print(message)

            stamp = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d_%H-%M-%S")
            try:
                with tempfile.TemporaryDirectory(dir=store.temp) as temporary:
                    archive = Path(temporary) / f"{name}_{stamp}.zip"
                    caption = create_archive(store, archive, name, profile, timestamp)
                    size = archive.stat().st_size
                    if size > MAX_DOCUMENT:
                        raise BackupError(f"ZIP is {size:,} bytes. Telegram's upload limit is 50 MB.")
                    sent = 0
                    for chat in profile["chats"]:
                        try:
                            send_document(archive, profile["token"], chat, caption)
                        except BackupError as error:
                            report(f"Delivery to {chat} failed: {error}")
                        else:
                            sent += 1
                            report(f"Sent {archive.name} to {chat}.")
                    total = len(profile["chats"])
                    report(f"Delivery complete: {sent}/{total} recipients.")
                    return int(sent != total)
            except (BackupError, OSError, ValueError, RuntimeError) as error:
                report(f"Backup failed: {error}")
                return 1
    except Busy:
        if scheduled:
            return 0
        raise


def tick(store):
    status = 0
    for name in store.names():
        try:
            profile = store.load(name)
            if profile["enabled"] and time.time() >= profile["next_run"]:
                subprocess.Popen(
                    runner_command(store) + ["run", "--scheduled", "--", name],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True,
                )
        except (BackupError, OSError) as error:
            if name in store.names():
                print(f"{name}: {error}", file=sys.stderr)
                status = 1
    return status
