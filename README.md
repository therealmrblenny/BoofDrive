# BoofDrive

A small system tray app for Linux Mint (Cinnamon) that syncs chosen folders with
OneDrive **when you ask it to**. It's a friendly front end for
[rclone](https://rclone.org), not a clone of the Microsoft client: nothing is
transferred in the background, and every transfer shows a summary and asks once.

> A personal project, shared as is. It can delete and replace files, so keep a
> backup and try it on an unimportant folder first.

## What you need
- Linux Mint with Cinnamon. Other desktops with XApp tray support may work, but are untested.
- rclone 1.66 or newer (developed with 1.72): see [rclone.org/install](https://rclone.org/install/)
- Python 3.10+ with GTK 3 and XApp bindings, which Mint normally includes:
  `sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-xapp-1.0`

## Setting up
1. Connect rclone to your OneDrive: run `rclone config`, choose *New remote*, give
   it a name such as `OneDrive`, pick *Microsoft OneDrive* and follow the login.
   Check it with `rclone lsd OneDrive:`
2. Get BoofDrive and start it:

       git clone https://github.com/therealmrblenny/BoofDrive.git
       cd BoofDrive
       ./run.py

3. Click the blue cloud in the tray, then **+** to pair a folder on your PC with one
   on OneDrive. Typing a new name on either side creates that folder.
4. Optional: tick *Start BoofDrive when I log in* in Settings, or run `./install.sh`
   to get that plus a menu entry (`./install.sh --remove` reverses both).

BoofDrive never sees your password. rclone keeps the login in its own config file.

## Using it

| Button | What it does |
|---|---|
| ↑ | Copies new and changed files to the cloud. Never deletes, never overwrites a newer file. |
| ↓ | The same, towards this PC. |
| Circling arrows | Two-way sync (`rclone bisync`). Carries deletions across. |

- **Counts:** ↑ is what would be uploaded, ↓ is what would be downloaded.
- **Colours:** green is new or changed files; red is files a two-way sync would delete.
- **Red mark on the tray icon:** something needs you. Click it, and the question or
  problem is shown under its folder.
- **First two-way sync:** merges both sides and deletes nothing, so a file you had
  deleted on only one side comes back. Deletions and moves are tracked from then on.
- **Changed on both sides:** the newest keeps its name, and the other is kept with
  `.conflict` in its name.

### Undo
Files a transfer replaces or deletes are moved to a folder named after that transfer,
on the side they came from. **History → Undo this** puts them back.
- PC: `.boofdrive-undo` at the top of the same drive, or
  `~/.local/share/boofdrive/undo` for folders on the system drive
- Cloud: `.boofdrive-undo` at the top of the remote (this uses your cloud space)

Defaults: 14 days and 5 GB per side, oldest cleared first, newest always kept.

### Checking speed
Listing OneDrive is the slow part, so the last cloud listing is remembered for 30
minutes (see Settings) and kept up to date by BoofDrive's own transfers. This PC is
re-read every time. "Check now" and two-way sync always re-read the cloud.

## Limitations
- **No automatic sync.** It doesn't watch files or run on a schedule, by design.
- **No files-on-demand.** Paired folders are full copies on your PC.
- **Large folders are slow to check.** Tens of thousands of files can take minutes.
- **Counts can be out of date.** Cloud changes made elsewhere show up at the next cloud check.
- **Moved files look like one new and one old file.** ↑ uploads the new location but
  leaves the old copy on the cloud; only a two-way sync removes it.
- **OneDrive ignores upper/lower case.** It can't hold both `tank.stl` and `tank.STL`.
  BoofDrive skips such files, and won't two-way sync the folder until you rename one.
  Empty look-alike folders stop it too, as rclone could then delete the wrong files.
- **Undo isn't a backup.** It covers only BoofDrive's own transfers, for a limited
  time, and doesn't remove files a transfer added.
- **One job at a time**, and a whole remote can't be paired, only folders inside it.
- **Don't sync the same folder with another tool at the same time.**
- **Only used with personal OneDrive.** Other rclone remotes may work, but are untested.

## Where things live
- Settings: `~/.config/boofdrive/config.json` (including the `excludes` list;
  after changing it, remove and re-add folders you two-way sync)
- History, logs, sync state: `~/.local/share/boofdrive/` (history is kept 21 days)

## Tests

    python3 -m unittest

They run real rclone on temporary local folders and never touch a real remote.

## Licence

[MIT](LICENSE)
