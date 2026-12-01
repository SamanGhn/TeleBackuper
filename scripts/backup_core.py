import errno
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

if os.name == "posix":
    import fcntl
else:
    import msvcrt


ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"[\w][\w .-]{0,62}[\w-]|\w")
TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
CHAT = re.compile(r"-?[1-9][0-9]{0,18}|@[A-Za-z0-9_]{5,32}")
HOURS = 24 * 365


class BackupError(Exception):
    pass


class Busy(BackupError):
    pass


def local_time(timestamp=None):
    moment = datetime.now(timezone.utc) if timestamp is None else datetime.fromtimestamp(timestamp, timezone.utc)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z (UTC%z)")


def source_path(value):
    if not value.isprintable():
        raise BackupError("Paths must contain printable characters.")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise BackupError("Enter an absolute file or directory path.")
    if path == path.parent:
        return path
    if path.name == "..":
        return path.resolve()
    return path.parent.resolve() / path.name


@contextmanager
def locked(path, blocking=True):
    with path.open("a+b") as handle:
        if os.name == "posix":
            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            operation = lambda: fcntl.flock(handle, flags)
        else:
            flags = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            operation = lambda: msvcrt.locking(handle.fileno(), flags, 1)
        try:
            operation()
        except OSError as error:
            if not blocking and error.errno in (errno.EAGAIN, errno.EACCES):
                raise Busy("This backup is already running.") from None
            raise
        yield


class Store:
    def __init__(self, home):
        self.home = home.resolve()
        self.profiles = self.home / "backups"
        self.runtime = self.home / "runtime"
        self.temp = self.runtime / "temp"
        self.logs = self.runtime / "logs"
        self.locks = self.runtime / "locks"
        for directory in (self.home, self.profiles, self.runtime, self.temp, self.logs, self.locks):
            if directory != self.home and directory.is_symlink():
                raise BackupError(f"Data directory cannot be a symbolic link: {directory}")
            directory.mkdir(mode=0o700, exist_ok=True, parents=True)
            if directory != self.home:
                directory.chmod(0o700)

    def state_lock(self):
        return locked(self.locks / "state.lock")

    def job_lock(self, name):
        self.directory(name)
        return locked(self.locks / f"job-{name}.lock", blocking=False)

    def directory(self, name):
        if not NAME.fullmatch(name):
            raise BackupError("Start with a letter, number or underscore. Use up to 64 characters.")
        directory = self.profiles / name
        if directory.is_symlink():
            raise BackupError(f"Backup directory cannot be a symbolic link: {name}")
        return directory

    def names(self):
        return sorted(
            (entry.name for entry in self.profiles.iterdir()
             if NAME.fullmatch(entry.name) and not entry.is_symlink()
             and entry.is_dir() and (entry / "profile.json").is_file()),
            key=str.casefold,
        )

    def load(self, name):
        file = self.directory(name) / "profile.json"
        if file.is_symlink():
            raise BackupError(f"Profile cannot be a symbolic link: {name}")
        try:
            with file.open(encoding="utf-8") as handle:
                profile = json.load(handle)
        except FileNotFoundError:
            raise BackupError(f"Backup '{name}' was not found.") from None
        except (ValueError, UnicodeError):
            raise BackupError(f"Backup '{name}' has an invalid profile.") from None
        if not (
            isinstance(profile, dict)
            and type(profile.get("hours")) is int and 1 <= profile["hours"] <= HOURS
            and type(profile.get("enabled")) is bool
            and type(profile.get("next_run")) in (int, float)
            and 0 <= profile["next_run"] < 10**11
            and isinstance(profile.get("token"), str) and TOKEN.fullmatch(profile["token"])
            and isinstance(profile.get("paths"), list) and profile["paths"]
            and all(isinstance(value, str) and value for value in profile["paths"])
            and isinstance(profile.get("chats"), list) and profile["chats"]
            and all(isinstance(chat, str) and CHAT.fullmatch(chat) for chat in profile["chats"])
        ):
            raise BackupError(f"Backup '{name}' has an invalid profile.")
        return profile

    def save(self, name, profile):
        directory = self.directory(name)
        directory.mkdir(mode=0o700, exist_ok=True)
        fd, scratch = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(profile, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(scratch, directory / "profile.json")
        finally:
            Path(scratch).unlink(missing_ok=True)

    def excluded(self, path):
        return any(path == directory or directory in path.parents
                   for directory in (self.profiles, self.runtime))

    def log(self, name, message):
        with (self.logs / f"{name}.log").open("a", encoding="utf-8") as handle:
            handle.write(f"[{local_time()}] {message}\n")

    def migrate(self):
        imported = []
        with self.state_lock():
            for entry in self.profiles.iterdir():
                legacy = entry / "config.env"
                if (entry.is_symlink() or not entry.is_dir() or not legacy.is_file()
                        or (entry / "profile.json").exists()):
                    continue
                try:
                    name = entry.name
                    self.directory(name)
                    values = {}
                    for line in legacy.read_text(encoding="utf-8").splitlines():
                        key, sep, value = line.partition("=")
                        if sep:
                            values[key] = value[1:-1] if value.startswith('"') and value.endswith('"') else value
                    hours_text = values["INTERVAL"]
                    if hours_text.endswith("h"):
                        hours_text = hours_text[:-1]
                    token = values["TELEGRAM_BOT_TOKEN"]
                    chat = values["TELEGRAM_ADMIN_ID"]
                    if not (hours_text.isdecimal() and 1 <= int(hours_text) <= HOURS
                            and TOKEN.fullmatch(token) and CHAT.fullmatch(chat)
                            and values.get("ENABLED") in ("true", "false")):
                        raise BackupError("Invalid settings.")
                    paths = list(dict.fromkeys(str(source_path(str(Path.home() / value)))
                                               for value in (entry / "paths.list").read_text(
                                                   encoding="utf-8").splitlines() if value))
                    if not paths:
                        raise BackupError("No paths.")
                    hours = int(hours_text)
                    self.save(name, {
                        "paths": paths,
                        "hours": hours,
                        "token": token,
                        "chats": [chat],
                        "enabled": values["ENABLED"] == "true",
                        "next_run": next_run(hours),
                        "description": values.get("DESCRIPTION", ""),
                    })
                    imported.append(name)
                except (BackupError, KeyError, OSError, ValueError):
                    print(f"Could not import legacy profile {entry.name!r}. Check its settings.",
                          file=sys.stderr)
        return imported


def next_run(hours):
    return time.time() + hours * 3600


def runner_command(store):
    return [sys.executable, str(ROOT / "scripts" / "telebackuper.py"), "--home", str(store.home)]


def legacy_cron(line, script):
    fields = line.split(maxsplit=5)
    if len(fields) != 6 or fields[:5] not in (
        ["0", "*", "*", "*", "*"],
        ["0", "*/2", "*", "*", "*"],
        ["0", "*/6", "*", "*", "*"],
        ["0", "*/12", "*", "*", "*"],
    ):
        return False
    try:
        command = shlex.split(fields[5])
    except ValueError:
        return False
    if command[:1] == ["bash"]:
        command = command[1:]
    return (len(command) == 2 and command[0] == script
            and NAME.fullmatch(command[1]) is not None)


def install_cron(store):
    command = shlex.join(runner_command(store) + ["tick"])
    if "%" in command or any(ord(char) < 32 for char in command):
        raise BackupError("The install and data paths cannot contain % or control characters.")
    env = dict(os.environ, LC_ALL="C")
    marker = f"# TeleBackuper managed {shlex.quote(str(store.home))}"
    job = f"* * * * * {command} {marker}"
    try:
        result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, env=env)
        if result.returncode and "no crontab for " not in result.stderr:
            raise BackupError("Could not read the user's crontab.")
        old = result.stdout.splitlines()
        legacy = str(ROOT / "scripts" / "run-backup.sh")
        # Only replace old jobs for profiles successfully imported from this installation.
        imported = {name for name in store.names()
                    if (store.directory(name) / "config.env").is_file()}
        kept = []
        for line in old:
            if line.endswith(f" {marker}"):
                continue
            if store.home == ROOT and legacy_cron(line, legacy):
                if shlex.split(line.split(maxsplit=5)[5])[-1] in imported:
                    continue
            kept.append(line)
        new = [*kept, job]
        if new != old:
            result = subprocess.run(["crontab", "-"], input="\n".join(new) + "\n",
                                    capture_output=True, text=True, env=env)
            if result.returncode:
                raise BackupError("Could not install the scheduler in the user's crontab.")
    except FileNotFoundError:
        raise BackupError("crontab is unavailable. Run install/prerequisites.sh first.") from None
