#!/usr/bin/env python3

import argparse
import getpass
import os
import shutil
import sys
from pathlib import Path

from backup_core import BackupError, CHAT, HOURS, ROOT, Store, TOKEN, install_cron, local_time, next_run, source_path
from backup_delivery import run_backup, send_document, tick


def style(text, code):
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb":
        return f"\033[{code}m{text}\033[0m"
    return text


def heading(title):
    print(f"\n{style('TeleBackuper', '1;36')}  /  {style(title, '1')}")
    print(style("─" * 50, "36"))


def notice(message):
    print(f"  {style(message, '33')}")


def state_label(enabled):
    return style("ENABLED", "32") if enabled else style("DISABLED", "33")


def ask(label):
    return input(f"  {label} › ").strip()


def menu(items, allow_blank=False):
    for key, label in items.items():
        print(f"  {style(key, '1;36')}  {label}")
    while True:
        choice = ask("Select").lower()
        if choice in items or (allow_blank and not choice):
            return choice
        notice("Choose one of the listed options.")


def validated(label, validator, optional=False, secret=False):
    while True:
        prompt = f"  {label} › "
        reader = getpass.getpass if secret else input
        raw = reader(prompt).strip()
        if optional and raw in ("", "EMPTY"):
            return None
        try:
            return validator(raw)
        except (BackupError, OSError, ValueError, RuntimeError) as error:
            notice(str(error))


def entered_path(store, text):
    path = source_path(text)
    if store.excluded(path):
        raise BackupError("Select a path outside TeleBackuper's own data directories.")
    if not path.exists() and not path.is_symlink():
        raise BackupError("That file or directory does not exist.")
    return str(path)


def entered_chat(text):
    if not CHAT.fullmatch(text):
        raise BackupError("Enter a Telegram chat ID (e.g. 123456789) or a channel @username.")
    return text.lower()


def entered_token(text):
    if not TOKEN.fullmatch(text):
        raise BackupError("Enter a valid bot token from @BotFather.")
    return text


def entered_hours(text):
    if not text.isdecimal() or len(text) > 4 or not 1 <= int(text) <= HOURS:
        raise BackupError(f"Enter a whole number from 1 to {HOURS} hours.")
    return int(text)


def collect(label, validator, existing=()):
    values = list(existing)
    print(f"  Enter one {label.lower()} per line. Press Enter on an empty line to finish.")
    while True:
        value = validated(label, validator, optional=True)
        if value is None:
            if values:
                return values
            notice(f"Add at least one {label.lower()}.")
        elif value in values:
            notice("Already added.")
        else:
            values.append(value)


def add_backup(store):
    heading("NEW BACKUP")

    def available(name):
        directory = store.directory(name)
        if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
            raise BackupError("A backup with that name already exists.")
        return name

    name = validated("Backup name (Enter to cancel)", available, optional=True)
    if name is None:
        return
    paths = collect("Path", lambda value: entered_path(store, value))
    hours = validated("Send every how many hours?", entered_hours)
    token = validated("Telegram bot token", entered_token, secret=True)
    chats = collect("Admin chat ID", entered_chat)

    with store.state_lock():
        available(name)
        install_cron(store)
        due = next_run(hours)
        store.save(name, {"paths": paths, "hours": hours, "token": token, "chats": chats,
                          "enabled": True, "next_run": due})
    print(f"  Created '{name}'. First scheduled run: {local_time(due)}")


def update(store, name, key, value, previous):
    with store.state_lock():
        profile = store.load(name)
        if profile[key] != previous:
            raise BackupError("Another session changed this setting. Open it again and retry.")
        profile[key] = value
        if key == "hours" or (key == "enabled" and value):
            profile["next_run"] = next_run(profile["hours"])
        if key == "enabled" and value:
            install_cron(store)
        store.save(name, profile)


def choose_entry(values):
    choices = {"0": "Back"}
    for number, value in enumerate(values, 1):
        choices[str(number)] = value
    selected = menu(choices)
    return None if selected == "0" else int(selected) - 1


def edit_list(store, name, key, label, validator):
    while True:
        original = store.load(name)[key]
        heading(f"{name}  /  {label.upper()}S")
        for value in original:
            print(f"  • {value}")
        choice = menu({"1": "Add", "2": "Replace", "3": "Remove", "0": "Back"})
        if choice == "0":
            return
        if choice == "1":
            values = collect(label, validator, original)
        else:
            if choice == "3" and len(original) == 1:
                notice(f"Keep at least one {label.lower()}.")
                continue
            index = choose_entry(original)
            if index is None:
                continue
            values = original.copy()
            if choice == "2":
                value = validated(f"New {label.lower()} (Enter to cancel)", validator, optional=True)
                if value is None:
                    continue
                if value != original[index] and value in original:
                    notice("Already added.")
                    continue
                values[index] = value
            else:
                values.pop(index)
        if values != original:
            update(store, name, key, values, original)
            print("  Saved.")


def manage_profile(store, name):
    while True:
        profile = store.load(name)
        enabled = profile["enabled"]
        heading(name)
        print(f"  {state_label(enabled)}  ·  Every {profile['hours']}h"
              f"  ·  {len(profile['paths'])} path(s)  ·  {len(profile['chats'])} recipient(s)")
        if enabled:
            print(f"  Next scheduled run: {local_time(profile['next_run'])}")
        print()
        action = menu({
            "1": "Manage paths", "2": "Manage admin chat IDs", "3": "Change bot token",
            "4": "Change interval", "5": "Disable backup" if enabled else "Enable backup",
            "6": "Run now", "7": "Delete backup", "0": "Back",
        })
        try:
            if action == "0":
                return
            if action == "1":
                edit_list(store, name, "paths", "Path", lambda value: entered_path(store, value))
            elif action == "2":
                edit_list(store, name, "chats", "Admin chat ID", entered_chat)
            elif action == "3":
                token = validated("New bot token (Enter to cancel)", entered_token, optional=True, secret=True)
                if token is not None:
                    update(store, name, "token", token, profile["token"])
                    print("  Token saved.")
            elif action == "4":
                hours = validated("New interval in hours (Enter to cancel)", entered_hours, optional=True)
                if hours is not None and hours != profile["hours"]:
                    update(store, name, "hours", hours, profile["hours"])
                    print("  Schedule updated.")
            elif action == "5":
                update(store, name, "enabled", not enabled, enabled)
                print(f"  {state_label(not enabled)}")
            elif action == "6":
                run_backup(store, name)
            elif action == "7" and ask(f"Type {name!r} to delete this profile") == name:
                with store.job_lock(name), store.state_lock():
                    shutil.rmtree(store.directory(name))
                print(f"  Deleted '{name}'.")
                return
        except (BackupError, OSError) as error:
            notice(str(error))


def manage(store):
    while True:
        heading("MANAGE")
        names = store.names()
        choices = {"a": "Add a backup"}
        if not names:
            print("  No backup profiles yet.\n")
        for number, name in enumerate(names, 1):
            try:
                profile = store.load(name)
                label = f"{state_label(profile['enabled'])}  ·  Every {profile['hours']}h"
            except BackupError:
                label = style("INVALID PROFILE", "31")
            choices[str(number)] = f"{name}  ·  {label}"
        choices["0"] = "Back"
        action = menu(choices)
        try:
            if action == "0":
                return
            if action == "a":
                add_backup(store)
            else:
                manage_profile(store, names[int(action) - 1])
        except (BackupError, OSError) as error:
            notice(str(error))


def setup(store, name=None):
    store.migrate()
    with store.state_lock():
        if name is not None:
            store.load(name)
        install_cron(store)
    print("  Scheduler configured for the current user.")


def main_menu(store):
    migrated = store.migrate()
    if migrated:
        print(f"  Imported {len(migrated)} legacy profile(s).")
        try:
            with store.state_lock():
                install_cron(store)
        except BackupError as error:
            notice(str(error))
            notice("Use 'Configure scheduler' to retry.")
    while True:
        heading("BACKUP MANAGER")
        action = menu({"1": "MANAGE", "2": "Configure scheduler", "0": "Exit"})
        if action == "0":
            return
        try:
            if action == "1":
                manage(store)
            else:
                setup(store)
        except (BackupError, OSError) as error:
            notice(str(error))


def main():
    parser = argparse.ArgumentParser(description="Manage scheduled Telegram backups.")
    parser.add_argument("--home", type=Path, default=Path(os.environ.get("TELEBACKUPER_HOME") or ROOT),
                        help="Directory holding backups/ and runtime/")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("add")
    commands.add_parser("tick")
    configure = commands.add_parser("setup")
    configure.add_argument("name", nargs="?")
    run = commands.add_parser("run")
    run.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    run.add_argument("name")
    send = commands.add_parser("send")
    send.add_argument("file", type=Path)
    send.add_argument("token")
    send.add_argument("chat")
    send.add_argument("caption", nargs="?", default="")
    args = parser.parse_args()
    try:
        if args.command == "send":
            send_document(args.file, args.token, args.chat, args.caption)
            return 0
        store = Store(args.home)
        if args.command == "run":
            return run_backup(store, args.name, args.scheduled)
        if args.command == "tick":
            return tick(store)
        if args.command == "setup":
            setup(store, args.name)
        elif args.command == "add":
            add_backup(store)
        else:
            main_menu(store)
    except (EOFError, KeyboardInterrupt):
        print("\n  Exiting.")
        return 130
    except (BackupError, OSError) as error:
        print(f"TeleBackuper: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
