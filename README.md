# btrfs-space

GTK4/libadwaita app that shows where the space on a Btrfs filesystem went, and lets you do something about it.

Single file, Python 3, no pip dependencies.

## What it does

- **Overview:** disk usage, chunk allocation, unallocated space.
- **Subvolumes and snapshots:** how much each snapshot frees if deleted (exclusive vs shared). Uses qgroups if enabled, otherwise `btrfs filesystem du`, cached between scans.
- **Compare:** snapshot vs live subvolume, browsed folder by folder. Hidden files and folders (`.cache`, `.config`, ...) are listed last, or can be hidden. Open or restore single files.
- **Snapshots:** create, delete, daily schedule with pruning.
- **Maintenance:** scrub, balance, device error counters, btrfsmaintenance timers.
- **Backups:** btrbk to another Btrfs disk.

Scanning and comparing are read-only. Everything else is an explicit action.

## Install

Debian/Ubuntu:

```
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 btrfs-progs rsync policykit-1
```

Optional: `btrbk` (backups), `btrfsmaintenance` (periodic jobs).

## Run

```
python3 btrfs-space.py
```

Root work goes through `pkexec`. On first use the script copies itself to `/usr/local/libexec/btrfs-space.py` (root-owned) so schedules and backups can run from systemd. Schedules, backups and maintenance settings write to `/etc` and systemd.

To limit the app to specific mount points:

```
BTRFS_SPACE_ONLY=/mnt/a,/mnt/b python3 btrfs-space.py
```

## Development

`btrfs-space.py` is built from `src/NN_*.py`. Edit the fragments, then:

```
python3 build.py          # rebuild btrfs-space.py
python3 build.py --check  # fail if it is out of date
```

A fragment may only use names from itself or lower-numbered fragments; the build enforces it.

Tests:

```
python3 -m unittest discover -s tests              # no root, no Btrfs
sudo python3 tests/integration.py -v               # throwaway loopback Btrfs
```

`tests/MANUAL.md` covers the GUI and systemd parts.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
