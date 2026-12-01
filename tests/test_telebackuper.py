import contextlib
import io
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import backup_core
import backup_delivery
import telebackuper


class TeleBackuperTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.store = backup_core.Store(self.home)
        self.paths = []
        for name in ("item one.txt", "item two.txt", "item three.txt"):
            path = self.home / name
            path.write_text(name, encoding="utf-8")
            self.paths.append(str(path))

    def menu(self, choices, tokens=()):
        screen = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(screen))
            stack.enter_context(patch("builtins.input", side_effect=choices))
            stack.enter_context(patch("getpass.getpass", side_effect=tokens))
            stack.enter_context(patch("telebackuper.install_cron"))
            telebackuper.main_menu(self.store)
        return screen.getvalue()

    def test_manage_create_edit_disable_enable_delete(self):
        first, second, third = self.paths
        screen = self.menu([
            "1", "Demo backup", first, second, "EMPTY", "5", "123", "456", "",
            "2", "1", "1", "1", third, "", "3", "2", "0",
            "2", "2", "2", "789", "1", "-456", "", "3", "1", "0",
            "3", "4", "7", "5", "0", "0", "0",
        ], ["1:first", "2:replacement"])
        self.assertIn("[1]  Add new backup", screen)
        self.assertIn("[2]  Manage backups", screen)
        self.assertIn("[1]  Demo backup", screen)
        self.assertIn("DISABLED", screen)
        self.assertNotIn("2:replacement", screen)
        profile = self.store.load("Demo backup")
        self.assertEqual(profile["paths"], [first, third])
        self.assertEqual(profile["chats"], ["789", "-456"])
        self.assertEqual(profile["token"], "2:replacement")
        self.assertEqual(profile["hours"], 7)
        self.assertFalse(profile["enabled"])

        with patch("backup_delivery.create_archive") as archive:
            self.assertEqual(backup_delivery.run_backup(self.store, "Demo backup", scheduled=True), 0)
            archive.assert_not_called()
        self.menu(["2", "1", "5", "0", "0", "0"])
        self.assertTrue(self.store.load("Demo backup")["enabled"])
        self.menu(["2", "1", "7", "0", "0", "0", "0"])
        self.assertEqual(self.store.names(), ["Demo backup"])
        self.menu(["2", "1", "7", "1", "0", "0"])
        self.assertEqual(self.store.names(), [])
        self.assertTrue(Path(first).exists())

    def test_numeric_menu_empty_and_named_profiles(self):
        screen = self.menu(["a", "2", "1", "0", "0"])
        self.assertEqual(screen.count("Enter one of the numbers shown above."), 2)
        manager = screen.split("  /  Manage backups", 1)[1].split("  /  Main menu", 1)[0]
        self.assertIn("No backups found.", manager)
        self.assertIn("[0]  Back to main menu", manager)
        self.assertNotIn("[1]", manager)

        self.store.save("Zeta", dict(self.profile(self.paths), enabled=False))
        self.store.save("Alpha", self.profile(self.paths))
        screen = self.menu(["2", "2", "0", "0", "0"])
        self.assertIn("[1]  Alpha  ·  ENABLED", screen)
        self.assertIn("[2]  Zeta  ·  DISABLED", screen)
        self.assertIn("Manage backups  /  Zeta", screen)
        self.assertIn("[5]  Enable backup", screen)

    def profile(self, paths):
        return {"paths": paths, "hours": 5, "token": "1:secret",
                "chats": ["123", "456"], "next_run": 0, "enabled": True}

    def test_one_zip_for_every_recipient_and_no_duplicate_scheduled_run(self):
        name = "Daily"
        self.store.save(name, self.profile([str(self.home), self.paths[0]]))
        deliveries = []

        def send(path, token, chat, caption):
            with ZipFile(path) as archive:
                files = archive.namelist()
                for source in self.paths:
                    source = Path(source)
                    member = source.relative_to(source.anchor).as_posix()
                    self.assertEqual(files.count(member), 1)
                    self.assertEqual(archive.read(member).decode(), source.name)
                self.assertFalse(any("/backups/" in file or "/runtime/" in file for file in files))
            self.assertIn(f"Backup · {name}", caption)
            self.assertIn("Created:", caption)
            self.assertIn("UTC", caption)
            self.assertIn(self.paths[0], caption)
            self.assertIn("every 5 hour(s)", caption)
            deliveries.append((path.read_bytes(), chat))
            if chat == "123":
                raise backup_core.BackupError("Recipient unavailable")

        with patch("backup_delivery.send_document", side_effect=send):
            self.assertEqual(backup_delivery.run_backup(self.store, name, scheduled=True), 1)
            self.assertEqual(backup_delivery.run_backup(self.store, name, scheduled=True), 0)
        self.assertEqual([chat for _, chat in deliveries], ["123", "456"])
        self.assertEqual(deliveries[0][0], deliveries[1][0])
        self.assertEqual(list(self.store.temp.iterdir()), [])
        log = (self.store.logs / f"{name}.log").read_text(encoding="utf-8")
        self.assertIn("Delivery to 123 failed", log)
        self.assertIn("1/2 recipients", log)

    def test_long_caption_keeps_full_path_list_in_zip(self):
        paths = []
        for number in range(24):
            path = self.home / f"{number:02d}-{'😀' * 18}.txt"
            path.touch()
            paths.append(str(path))
        output = self.store.temp / "archive.zip"
        caption = backup_delivery.create_archive(self.store, output, "Long", self.profile(paths), 0)
        self.assertTrue(backup_delivery.caption_fits(caption))
        self.assertIn("TELEBACKUPER-PATHS.txt", caption)
        with ZipFile(output) as archive:
            self.assertEqual(archive.read("TELEBACKUPER-PATHS.txt").decode().splitlines(), paths)

    def test_upload_checks_multipart_body_and_telegram_result(self):
        source = Path(self.paths[0])
        with patch("backup_delivery.urlopen") as open_url:
            response = open_url.return_value
            response.getcode.return_value = 200
            response.read.return_value = json.dumps({"ok": True}).encode()

            def request(req, *, timeout):
                upload = b"".join(req.data)
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(req.full_url, "https://api.telegram.org/bot1:secret/sendDocument")
                self.assertEqual(len(upload), int(req.get_header("Content-length")))
                self.assertIn(b'name="chat_id"\r\n\r\n-456', upload)
                self.assertIn(b'name="caption"\r\n\r\nBackup caption', upload)
                self.assertIn(source.read_bytes(), upload)
                return response

            open_url.side_effect = request
            backup_delivery.send_document(source, "1:secret", "-456", "Backup caption")
            open_url.side_effect = HTTPError(
                "https://api.telegram.org/bot1:secret/sendDocument", 400, "Bad Request", {},
                io.BytesIO(b'{"ok": false, "description": "Chat not found"}'),
            )
            with self.assertRaisesRegex(backup_core.BackupError, "Chat not found"):
                backup_delivery.send_document(source, "1:secret", "-456", "Backup caption")

    def test_migration_and_idempotent_cron_setup(self):
        directory = self.store.profiles / "Legacy"
        directory.mkdir()
        (directory / "config.env").write_text(
            'INTERVAL="2h"\nTELEGRAM_BOT_TOKEN="1:secret"\nTELEGRAM_ADMIN_ID="123"\n'
            'DESCRIPTION="$(do not evaluate)"\nENABLED=false\n', encoding="utf-8",
        )
        (directory / "paths.list").write_text(self.paths[0] + "\n", encoding="utf-8")
        self.assertEqual(self.store.migrate(), ["Legacy"])
        self.assertEqual(self.store.migrate(), [])
        profile = self.store.load("Legacy")
        self.assertEqual(profile["description"], "$(do not evaluate)")
        self.assertEqual(profile["chats"], ["123"])
        self.assertFalse(profile["enabled"])

        old_runner = shlex.quote(str(self.home / "scripts" / "run-backup.sh"))
        unrelated = "@daily /usr/local/bin/other-job"
        previous = f"{unrelated}\n0 */2 * * * {old_runner} Legacy\n"
        writes = []

        def crontab(args, **options):
            if args[1] == "-l":
                return subprocess.CompletedProcess(args, 0, stdout=writes[-1] if writes else previous)
            writes.append(options["input"])
            return subprocess.CompletedProcess(args, 0)

        with patch("backup_core.ROOT", self.home), patch("backup_core.subprocess.run", side_effect=crontab):
            backup_core.install_cron(self.store)
            backup_core.install_cron(self.store)
        self.assertEqual(len(writes), 1)
        lines = writes[0].splitlines()
        self.assertEqual(lines[0], unrelated)
        self.assertEqual(len(lines), 2)
        self.assertIn("TeleBackuper managed", lines[1])

    def test_tick_only_launches_due_enabled_profiles(self):
        profile = self.profile(self.paths)
        self.store.save("Due backup", profile)
        self.store.save("Future", dict(profile, next_run=backup_core.next_run(5)))
        self.store.save("Paused", dict(profile, enabled=False))
        with patch("backup_delivery.subprocess.Popen") as launch:
            self.assertEqual(backup_delivery.tick(self.store), 0)
        launch.assert_called_once()
        command = launch.call_args[0][0]
        self.assertEqual(command[-4:], ["run", "--scheduled", "--", "Due backup"])


if __name__ == "__main__":
    unittest.main()
