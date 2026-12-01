# TeleBackuper

Schedule ZIP backups of files and directories on Linux and deliver them to one or more Telegram chats.

## Install

On Debian or Ubuntu with Python 3.8 or later:

```sh
git clone https://github.com/SamanGhn/TeleBackuper.git
cd TeleBackuper
sudo sh install/prerequisites.sh
sh bin/backup-manager.sh
```

Run the menu as the account that can read the files you want to back up. The first profile registers the scheduler in that user's crontab. Keep the checkout in place, or use **Configure scheduler** after moving it.

## Manage backups

1. Select **1 · Add new backup** from the main menu and enter a name.
2. Enter one absolute file or directory path per line. Press Enter on a blank line, or type `EMPTY`, when done.
3. Enter the interval in whole hours, followed by the bot token from @BotFather.
4. Enter one admin chat ID per line and finish with a blank line. For direct messages, each recipient must start the bot first. For groups or channels, give the bot permission to post.

Select **2 · Manage backups** to see your existing profiles. Enter a profile's number to add, replace or remove paths and recipients, change the token or schedule, enable or disable it, run it immediately, or delete it. Enter **0** to go back in any submenu. A disabled profile keeps all its settings. When you create a profile, enable it, or change its interval, its next run is one interval away. Cron checks due times once a minute. **Run now** leaves the recurring schedule in place.

## Delivery and storage

Each run creates one ZIP with all selected paths and sends a copy to every configured chat. The caption includes the profile name, local date and time with UTC offset, the interval, and the paths. When the caption is too long, the complete list is included in `TELEBACKUPER-PATHS.txt` inside the ZIP. The [Telegram Bot API](https://core.telegram.org/bots/api#senddocument) limits uploads to 50 MB. Select smaller inputs if a ZIP exceeds that limit.

ZIP entries preserve the path hierarchy without leading slashes. Symbolic links are stored as links and sockets are skipped. TeleBackuper's own `backups/` and `runtime/` directories are excluded when archiving a parent directory.

Profiles are stored in the checkout's private `backups/` directory and delivery results in `runtime/logs/`. ZIPs are temporary. To use a separate data directory, set `TELEBACKUPER_HOME` to an absolute path before launching the menu.

When upgrading an older installation, run the menu from the same checkout and as the same user. It imports legacy profiles found in `backups/` and updates their old cron entries. Use **Configure scheduler** if you need to repeat cron setup.
