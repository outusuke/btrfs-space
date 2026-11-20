# Manual test checklist

Three layers of testing:

1. `python3 -m unittest discover -s tests`: no root, no Btrfs, no GTK. Run this first.
2. `sudo python3 tests/integration.py -v`: runs the root helpers (scan, snapshot create/delete,
   compare, restore, scheduled run and prune) against ONE throwaway loopback Btrfs it creates
   and removes itself. It touches nothing else and writes nothing under /etc or /usr.
   Needs `btrfs-progs` and `rsync`. This replaces most of sections 2 and 4 below.
3. This list: what is left, the GUI and systemd.

**Use a throwaway loopback filesystem, not your real disks.**

**Guard rail:** start the app as `BTRFS_SPACE_ONLY=/mnt/a python3 btrfs-space.py` (or
`/mnt/a,/mnt/b`). The drop-down then lists only those mount points, the window title says
"(restricted)", and the backup destination list is limited to them too. If the path matches
nothing, the app shows "No mounted btrfs filesystems found" instead of falling back to your disks.
Schedules, backups and the Maintenance tab still write to /etc and systemd (see section 8).

## 0. Set up a scratch Btrfs (and a second one)

```bash
cd /tmp
truncate -s 2G a.img b.img
mkfs.btrfs -q a.img && mkfs.btrfs -q b.img
sudo mkdir -p /mnt/a /mnt/b
sudo mount -o loop a.img /mnt/a
sudo mount -o loop b.img /mnt/b
sudo btrfs subvolume create /mnt/a/@home
sudo btrfs subvolume create /mnt/a/@data
echo one | sudo tee /mnt/a/@home/file.txt
sudo btrfs subvolume snapshot -r /mnt/a/@home /mnt/a/snap-home-1
echo two | sudo tee /mnt/a/@home/file.txt      # now differs from the snapshot
```

Cleanup at the end: `sudo umount /mnt/a /mnt/b; rm /tmp/a.img /tmp/b.img`.
Two filesystems are needed for sections 3 and 6.

Run the app with `BTRFS_SPACE_ONLY=/mnt/a,/mnt/b python3 btrfs-space.py`. Look for tracebacks in the terminal as you go.

## 1. Scan and overview

- [ ] Press Scan. One password prompt appears, then the overview, chunks and subvolume list fill in.
- [ ] Rows start as "measuring…" and become "frees X". `@home`, `@data` and `snap-home-1` are listed.
- [ ] A subvolume with snapshots (`@home` and `snap-home-1`) shows a second line "Together with <other names>: X" on each of those rows once measuring is done; `@data` alone does not.
- [ ] With quotas off, the Overview shows "Make size measuring fast". Turn on: confirm, wait, the app rescans and sizes appear almost at once; the row is gone. (Undo: `sudo btrfs quota disable <mnt>`.)
- [ ] Snapshot compare: the open button on a row offers snapshot/current file and folder; "Hide hidden files and folders" drops dot paths; with it off, dot folders/files are listed after the normal ones. The "Where the changes are" list skips single-folder levels (a home snapshot opens inside your user folder, not on one row), and each row drills one folder deeper; "‹ Back" goes up; "Files directly in this folder" and "Show every file in here" list files.
- [ ] Press Cancel on the loading page while measuring. The app returns to the idle page, with no leftover prompt.
- [ ] Window at its default width (900 px): the header bar (drop-down, tabs, scan button) is not clipped and the terminal shows no "exceeds ... width" warning.
- [ ] Rescan: old results stay visible, a "Scanning…" toast shows, and results refresh.
- [ ] Fix check (scan died early): in a second terminal run `sudo pkill -f "btrfs-space.py --scan"`
      while sizes are measuring. Expect a "Scan stopped early" toast.

## 2. Temp-dir leak fix (also covered by `tests/integration.py`)

```bash
ls -d /tmp/btrfs-space-* 2>/dev/null | wc -l            # note the number
sudo python3 btrfs-space.py --scan 00000000-0000-0000-0000-000000000000
ls -d /tmp/btrfs-space-* 2>/dev/null | wc -l            # must be unchanged
```

- [ ] Mount fails with an error message, and the count did not grow.
- [ ] After normal use (scan, compare, close), `findmnt | grep btrfs-space` shows no stale mounts.

## 3. Scheduled snapshots, including the two-filesystem fix

- [ ] On filesystem A (`/mnt/a`): Snapshots tab, turn on Automatic snapshots, pick `@home`, Apply.
      Confirm. "Schedule saved." appears.
- [ ] `systemctl list-timers btrfs-space-snap.timer` shows the timer. `/etc/btrfs-space/schedule.json` exists.
- [ ] Preview lists "Would create ...". Run now creates `_btrfs-space-auto/@home/auto-...`.
      Run it several times (with Keep = 2) and confirm only the newest 2 stay.
- [ ] Switch the drop-down to filesystem B. The schedule section must say
      "Off · a schedule for another disk (xxxxxxxx) is installed; saving here replaces it",
      the switch must be off, and Preview and Run now must be greyed out.
- [ ] On B, press Apply with the switch on. The dialog must warn that it replaces the other disk's schedule.
- [ ] On B, turn the switch off and Apply. The dialog must say it removes the other disk's schedule.
- [ ] Failed update keeps the old schedule: on A, install a schedule, then make the timer file
      unreplaceable with `sudo chattr +i /etc/systemd/system/btrfs-space-snap.timer`
      (root ignores `chmod`). Change the time and Apply. Expect a "Failed" toast and the old
      time still in `schedule.json`. Undo with `sudo chattr -i` on the same file.
- [ ] Corrupt file: `echo '{"uuid":"x"}' | sudo tee /etc/btrfs-space/schedule.json`, restart the app.
      The Snapshots page must still load, with the schedule shown as Off.

## 4. Snapshots: create, compare, restore, delete (helpers covered by `tests/integration.py`; here check the GUI)

- [ ] Create a read-only snapshot of `@data` with the default name. It appears after the rescan.
- [ ] Open `snap-home-1`, press Compare. `file.txt` is listed as changed.
- [ ] Restore as copy. A `file.txt.restored` appears in `@home`. The original is untouched.
- [ ] Replace current file. `file.txt` now says `one`.
- [ ] Restore over a directory (add a folder to the snapshot, change it live, then try to replace it).
      Expect a one-line error toast, not a traceback, and no `.restoring` leftover.
- [ ] Leave the compare page while it is running. `pgrep rsync` shows nothing afterwards.
- [ ] Delete a snapshot. Deleting a non-snapshot subvolume (`@data`) must be refused by the helper.

## 5. Health tab, balance

- [ ] Start monitoring. Scrub status and the device counters appear.
- [ ] Start scrub, then Cancel. The status follows.
- [ ] Start a balance at "empty". The progress or idle state updates, and a "Balance finished" toast appears.

## 6. Backups (needs `btrbk`)

- [ ] Destination list shows filesystem B and not A.
- [ ] Save with destination B and one subvolume. `/etc/btrfs-space/btrbk.conf` and `backup.json` appear.
- [ ] Preview shows btrbk's plan and changes nothing. Run now sends a backup to `/mnt/b`.
- [ ] Cancel a running backup. `pgrep btrbk` shows nothing afterwards.
- [ ] Press Run now, and press Cancel while the password prompt is still open (or before it is answered). No backup starts afterwards.
- [ ] Corrupt file: `echo '{"uuid":"x"}' | sudo tee /etc/btrfs-space/backup.json`, restart. The Maintenance page must still load.
- [ ] `echo '{"uuid":"<A uuid>","subvols":["@home"],"dest_uuid":5,"dest_dir":"d","snap_days":1,"keep_days":1}'`
      written to `backup.json`, then `sudo python3 btrfs-space.py --bk-preview`, must say
      "bad backup settings", with no Python traceback.

## 7. Command line

- [ ] `python3 btrfs-space.py --scna` prints "unknown option" and the usage line, and exits non-zero (no window).
- [ ] `python3 btrfs-space.py --scan` prints "takes 1 argument(s)".
- [ ] No arguments opens the app.

## 8. Helper install and systemd run

- [ ] After the first root action, `ls -l /usr/local/libexec/btrfs-space.py` is root-owned and not group- or world-writable.
- [ ] Edit the app (add a comment), run it again. The next root action reinstalls the helper (one prompt only).
- [ ] `sudo systemctl start btrfs-space-snap.service && journalctl -u btrfs-space-snap -n 20`
      shows the JSON events, and the unit ends as success.
