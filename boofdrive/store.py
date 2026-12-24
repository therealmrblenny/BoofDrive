"""Settings, run history and undo-folder housekeeping (no GUI code here)."""
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

DEFAULTS = {
    "pairs": [],
    "history_days": 21,
    "undo_days": 14,
    "undo_max_gb": 5,
    "auto_check_minutes": 30,
    "excludes": [".~lock.*#", "~$*", "*.partial", ".Trash-*/**", "Thumbs.db",
                 "desktop.ini", ".DS_Store", ".boofdrive-undo/**"],
}
UNDO_DIR = ".boofdrive-undo"
ROOT = Path(__file__).resolve().parent.parent
RUN_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")


def _xdg(var, fallback):
    return Path(os.environ.get(var) or Path.home() / fallback)


def write_json(path, data, indent=2):
    """Write via a temp file so a crash can't leave a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False))
    os.replace(tmp, path)


def new_run_id():
    return time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def is_inside(child, parent):
    child, parent = child.rstrip("/"), parent.rstrip("/")
    return child == parent or child.startswith(parent + "/")


class Store:
    def __init__(self):
        self.config_file = _xdg("XDG_CONFIG_HOME", ".config") / "boofdrive/config.json"
        self.data = _xdg("XDG_DATA_HOME", ".local/share") / "boofdrive"
        self.runs_dir = self.data / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config = dict(DEFAULTS)
        if self.config_file.exists():
            self.config.update(json.loads(self.config_file.read_text()))
        self.config["pairs"] = list(self.config["pairs"])

    # ── start at login (the same file install.sh writes) ──────────
    @property
    def autostart_file(self):
        return _xdg("XDG_CONFIG_HOME", ".config") / "autostart/boofdrive.desktop"

    def starts_at_login(self):
        try:
            text = self.autostart_file.read_text()
        except OSError:
            return False
        # Mint's own Startup Applications tool switches entries off like this.
        return not re.search(r"^(X-GNOME-Autostart-enabled=false|Hidden=true)\s*$", text, re.M)

    def set_start_at_login(self, on):
        if on == self.starts_at_login():
            return
        if not on:
            self.autostart_file.unlink(missing_ok=True)
            return
        self.autostart_file.parent.mkdir(parents=True, exist_ok=True)
        self.autostart_file.write_text(
            "[Desktop Entry]\nType=Application\nName=BoofDrive\n"
            "Comment=Sync folders with OneDrive when you choose to\n"
            f'Exec=python3 "{ROOT}/run.py"\n'
            f"Icon={ROOT}/boofdrive/icons/boofdrive.svg\nCategories=Utility;FileTools;\n")

    def save(self):
        write_json(self.config_file, self.config)

    # ── folder pairs ──────────────────────────────────────────────
    @property
    def pairs(self):
        return self.config["pairs"]

    def pair_problem(self, local, remote):
        """Return (error, warning) for a proposed mapping."""
        if not local or not os.path.isabs(local):
            return "Choose a folder on this PC.", None
        name, sep, path = remote.partition(":")
        path = path.strip("/")
        if not name or not sep or not path:
            return "Choose a folder inside the remote, not the whole remote.", None
        if ".." in path.split("/") or path.split("/")[0] == UNDO_DIR:
            return "That remote folder can't be used.", None
        for private in (self.data, self.config_file.parent):
            if is_inside(str(private), local) or is_inside(local, str(private)):
                return "That folder contains BoofDrive's own data.", None
        warning = None
        for p in self.pairs:
            if p["local"] == local and p["remote"] == remote:
                return f"Already added as “{p['name']}”.", None
            if (is_inside(local, p["local"]) or is_inside(p["local"], local)
                    or is_inside(remote, p["remote"]) or is_inside(p["remote"], remote)):
                warning = f"Overlaps with “{p['name']}”, so some files belong to both."
        return None, warning

    def add_pair(self, name, local, remote):
        pair = {"id": uuid.uuid4().hex[:12], "name": name, "local": local, "remote": remote}
        self.pairs.append(pair)
        self.save()
        return pair

    def remove_pair(self, pair_id):
        """Forget a mapping. Never touches the user's files."""
        self.config["pairs"] = [p for p in self.pairs if p["id"] != pair_id]
        self.save()
        shutil.rmtree(self.data / "bisync" / pair_id, ignore_errors=True)
        for f in (self.data / "cache").glob(f"{pair_id}*"):
            f.unlink()

    # ── run history ───────────────────────────────────────────────
    def log_path(self, run_id):
        return self.runs_dir / f"{run_id}.log"

    def save_run(self, run):
        write_json(self.runs_dir / f"{run['id']}.json", run)

    def runs(self):
        """All runs, newest first."""
        out = []
        for f in self.runs_dir.glob("*.json"):
            try:
                out.append(json.loads(f.read_text()))
            except (OSError, ValueError):
                continue
        return sorted(out, key=lambda r: r["started"], reverse=True)

    def mark_interrupted(self):
        """Call once at start-up: anything still 'running' was cut off."""
        found = []
        for run in self.runs():
            if run["status"] == "running":
                run["status"] = "interrupted"
                self.save_run(run)
                found.append(run)
        return found

    # ── undo folders ──────────────────────────────────────────────
    def local_undo_root(self, local):
        """Same disk as the folder where possible, so moves are instant."""
        mount = os.path.realpath(local)
        while not os.path.ismount(mount):
            mount = os.path.dirname(mount)
        home_dev = os.stat(self.data).st_dev
        if os.stat(mount).st_dev != home_dev and os.access(mount, os.W_OK):
            root = os.path.join(mount, UNDO_DIR)
            if not is_inside(root, os.path.realpath(local)):
                return root
        return str(self.data / "undo")

    def undo_paths(self, pair, run_id):
        return {
            "local": f"{self.local_undo_root(pair['local'])}/{run_id}",
            "remote": f"{pair['remote'].split(':')[0]}:{UNDO_DIR}/{run_id}",
        }

    def expired_undos(self, now=None):
        """[(run, side)] to drop: too old, or oldest-first once over the cap.

        The newest undo on each side is kept even if it alone exceeds the cap,
        because that's the one you're most likely to need.
        """
        now = now or time.time()
        max_age = self.config["undo_days"] * 86400
        cap = self.config["undo_max_gb"] * 1024 ** 3
        drop = []
        for side in ("local", "remote"):
            total, first = 0, True
            for run in self.runs():
                info = (run.get("undo") or {}).get(side)
                if not info or run["status"] == "running":
                    continue
                total += info["bytes"]
                if now - run["started"] > max_age or (total > cap and not first):
                    drop.append((run, side))
                first = False
        return drop

    def prune_history(self, now=None):
        """Drop old history, but never while its undo files still exist."""
        limit = (now or time.time()) - self.config["history_days"] * 86400
        for run in self.runs():
            if run["started"] < limit and not run.get("undo") and run["status"] != "running":
                self.log_path(run["id"]).unlink(missing_ok=True)
                (self.runs_dir / f"{run['id']}.json").unlink(missing_ok=True)
