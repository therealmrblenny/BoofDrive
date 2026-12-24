"""Everything that talks to rclone (no GUI code here).

Flow: check() or plan() looks without touching -> user confirms -> execute().
"""
import ast
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime

from .store import RUN_ID, UNDO_DIR, new_run_id, write_json

UP, DOWN, SYNC, UNDO = "up", "down", "sync", "undo"
MAX_DELETE_PERCENT = 25
MTIME_SLACK = 1.0  # OneDrive stores whole seconds


class RcloneError(Exception):
    pass


class Cancelled(Exception):
    pass


@dataclass
class Change:
    kind: str          # copy | replace | delete | conflict
    side: str          # which side gets changed: local | remote
    path: str
    size: int = 0


@dataclass
class Plan:
    pair: dict
    action: str
    changes: list = field(default_factory=list)
    first_sync: bool = False
    big_change: str = ""   # rclone's safety message, if it raised one

    def count(self, kind, side=None):
        return sum(1 for c in self.changes if c.kind == kind and side in (None, c.side))

    def bytes(self, *kinds):
        return sum(c.size for c in self.changes if c.kind in kinds)


def parse_time(text):
    text = re.sub(r"(\.\d{6})\d+", r"\1", text).replace("Z", "+00:00")
    return datetime.fromisoformat(text).timestamp()


class Engine:
    def __init__(self, store, rclone="rclone", extra=()):
        self.store = store
        self.base = [rclone, *extra]
        self._proc = None
        self._cancel = threading.Event()
        self._feature_cache = {}

    # ── running rclone ────────────────────────────────────────────
    def cancel(self):
        self._cancel.set()
        proc = self._proc
        if proc and proc.poll() is None:
            proc.send_signal(signal.SIGINT)  # lets bisync shut down cleanly

    def reset_cancel(self):
        self._cancel.clear()

    def _start(self, args, **kw):
        if self._cancel.is_set():
            raise Cancelled()
        self._proc = subprocess.Popen(
            [*self.base, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            text=True, errors="replace", start_new_session=True, **kw)
        if self._cancel.is_set():
            self._proc.send_signal(signal.SIGINT)
        return self._proc

    def _output(self, args):
        """Run and return stdout. Any failure raises: never mistaken for 'no changes'."""
        proc = self._start(args, stderr=subprocess.PIPE)
        out, err = proc.communicate()
        if self._cancel.is_set():
            raise Cancelled()
        if proc.returncode:
            raise RcloneError(self._tidy(err) or f"rclone failed (code {proc.returncode})")
        return out

    @staticmethod
    def _tidy(err):
        lines = [re.sub(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d (\w+)\s*: ", "", l)
                 for l in err.strip().splitlines() if l.strip()]
        return lines[-1] if lines else ""

    def _stream(self, args, on_entry):
        """Run with JSON logging, passing each entry on. Returns (exit code, errors)."""
        proc = self._start([*args, "--use-json-log", "-v", "--color", "NEVER", "--stats", "1s",
                            "--stats-log-level", "NOTICE"], stderr=subprocess.STDOUT)
        errors = []
        for line in proc.stdout:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("level") in ("error", "critical", "fatal", "alert", "emergency"):
                obj = entry.get("object")
                errors.append(f"{obj}: {entry['msg']}" if obj else entry["msg"])
            on_entry(entry)
        proc.stdout.close()
        return proc.wait(), errors

    # ── remotes ───────────────────────────────────────────────────
    def remotes(self):
        return [l.strip() for l in self._quick(["listremotes"]).splitlines() if l.strip()]

    def remote_dirs(self, path):
        out = json.loads(self._quick(["lsjson", "--dirs-only", "--no-modtime", path]))
        return sorted((d["Name"] for d in out if d["Name"] != UNDO_DIR), key=str.lower)

    def make_remote_dir(self, path):
        self._quick(["mkdir", path])

    def _quick(self, args):
        """Small read-only helper that can run beside the current job."""
        p = subprocess.run([*self.base, *args], capture_output=True, text=True, timeout=120)
        if p.returncode:
            raise RcloneError(self._tidy(p.stderr))
        return p.stdout

    # ── comparing the two sides ───────────────────────────────────
    def _excludes(self):
        return [a for x in self.store.config["excludes"] for a in ("--exclude", x)]

    def _hash_type(self, remote):
        known = self._features(remote).get("Hashes") or []
        return "quickxor" if "quickxor" in known else known[0] if known else None

    def _features(self, remote):
        name = remote.split(":")[0]
        if name not in self._feature_cache:
            self._feature_cache[name] = json.loads(
                self._quick(["backend", "features", name + ":"]))
        return self._feature_cache[name]

    def _ignores_case(self, remote):
        return bool(self._features(remote).get("Features", {}).get("CaseInsensitive"))

    @staticmethod
    def _case_clashes(*listings):
        """Groups of paths that differ only by upper/lower case.

        OneDrive treats those as one file, so they'd overwrite each other.
        Folders count too, if differently spelled versions both hold files.
        """
        groups = {}
        for path in {p for listing in listings for p in listing}:
            while path:
                groups.setdefault(path.casefold(), set()).add(path)
                path = path.rpartition("/")[0]
        found = sorted(sorted(g) for g in groups.values() if len(g) > 1)
        # Report just the topmost clash, not everything beneath it.
        tops = {g[0].casefold() for g in found}
        return [g for g in found if not any(
            g[0].casefold().startswith(t + "/") for t in tops)]

    @staticmethod
    def _clash_list(clashes):
        shown = "; ".join(" and ".join(f"“{p}”" for p in g) for g in clashes[:3])
        return shown + (f"; and {len(clashes) - 3} more" if len(clashes) > 3 else "")

    def _stop_on_clashes(self, pair):
        """Empty folders count here: beside a look-alike, they can make bisync think
        the other folder's files are gone, and delete them from the cloud."""
        if not self._ignores_case(pair["remote"]):
            return
        local, saved = self._names(pair["local"]), self._load_cloud(pair)
        clashes = self._case_clashes(local)
        if clashes:
            raise RcloneError(
                "The cloud ignores upper/lower case, so it can't keep these apart: "
                f"{self._clash_list(clashes)}. On this PC, rename one of each (or delete it "
                "if it's an empty folder), then sync again.")
        if saved and not self._case_clashes(local, saved["files"]):
            return
        remote = self._names(pair["remote"])  # nothing remembered, or it clashes: look
        clashes = self._case_clashes(local, remote)
        if clashes:
            pairs = [(next((p for p in g if p in local), g[0]),
                      next((p for p in g if p not in local), g[-1])) for g in clashes]
            shown = "; ".join(f"“{here}” on this PC is “{there}” in the cloud"
                              for here, there in pairs[:3])
            more = f"; and {len(pairs) - 3} more" if len(pairs) > 3 else ""
            raise RcloneError(
                f"Same name, different upper/lower case: {shown}{more}. If they're the same "
                "thing, make the names match. If not, rename the one in the cloud (on the "
                "OneDrive website, say). Then sync again.")

    def _names(self, path):
        """Every file and folder, empty folders included."""
        return {f["Path"] for f in json.loads(self._output(
            ["lsjson", "-R", "--no-modtime", "--no-mimetype", *self._excludes(), path]))}

    def _list(self, path, hash_type=None):
        args = ["lsjson", "-R", "--files-only", "--no-mimetype", *self._excludes(), path]
        if hash_type:
            args += ["--hash", "--hash-type", hash_type]
        return {f["Path"]: (f["Size"], parse_time(f["ModTime"]),
                            (f.get("Hashes") or {}).get(hash_type))
                for f in json.loads(self._output(args))}

    @staticmethod
    def _need_local(pair):
        if not os.path.isdir(pair["local"]):
            raise RcloneError(f"{pair['local']} isn't there. Is the drive mounted?")

    # ── remembering the cloud listing (listing OneDrive is the slow part) ──
    def _cloud_file(self, pair):
        return self.store.data / "cache" / f"{pair['id']}.cloud.json"

    def _save_cloud(self, pair, files, when):
        write_json(self._cloud_file(pair), {"time": when, "files": files}, indent=None)

    def _load_cloud(self, pair):
        try:
            return json.loads(self._cloud_file(pair).read_text())
        except (OSError, ValueError):
            return None

    def _remember(self, plan, run):
        """Carry a finished run over to the remembered listing, or drop it if unsure."""
        pair, saved = plan.pair, self._load_cloud(plan.pair)
        if run["status"] != "ok":
            self._cloud_file(pair).unlink(missing_ok=True)
        elif plan.action == SYNC:  # bisync has just written down what the cloud holds
            files = {p: (*v, None) for p, v in self._last_sync(pair, "path2").items()}
            self._save_cloud(pair, files, run["started"])
        elif plan.action == UP and saved:
            for c in plan.changes:
                try:
                    st = os.stat(os.path.join(pair["local"], c.path))
                except OSError:
                    continue
                saved["files"][c.path] = (st.st_size, st.st_mtime, None)
            self._save_cloud(pair, saved["files"], saved["time"])

    def check(self, pair, max_age=0):
        """Compare both sides. Returns {'up', 'down', 'deleted'}: lists of Change.

        The PC is always read afresh. A remembered cloud listing is used if it's
        younger than max_age seconds; 'cloud_time' says when it was taken.

        'deleted' is what a two-way sync would delete, and from which side. Those
        files are also in up/down, because an arrow would copy them back instead.
        """
        self._need_local(pair)
        hash_type = self._hash_type(pair["remote"])
        saved = self._load_cloud(pair) if max_age else None
        if saved and 0 <= time.time() - saved["time"] < max_age:
            remote, cloud_time = saved["files"], saved["time"]
        else:
            cloud_time = time.time()
            remote = self._list(pair["remote"], hash_type)
            self._save_cloud(pair, remote, cloud_time)
        local = self._list(pair["local"])
        up, down, unsure = [], [], []
        for path, (size, mtime, _) in local.items():
            if path not in remote:
                up.append(Change("copy", "remote", path, size))
                continue
            rsize, rtime, rhash = remote[path]
            if size == rsize and abs(mtime - rtime) <= MTIME_SLACK:
                continue
            if size == rsize and rhash:
                unsure.append(path)
            else:
                self._differs(path, local, remote, up, down)
        for path, (size, _, _) in remote.items():
            if path not in local:
                down.append(Change("copy", "local", path, size))
        clashes = blocked = []
        if self._ignores_case(pair["remote"]):
            blocked = self._case_clashes(local, remote)
            # Empty look-alike folders only matter to a two-way sync, not to the arrows.
            clashes = self._case_clashes(local, remote, self._names(pair["local"]))
        same = self._same_content(pair, unsure, local, remote, hash_type)
        for path in unsure:
            if path not in same:
                self._differs(path, local, remote, up, down)
        deleted = self._deleted(pair, local, remote)
        tops = tuple(g[0].casefold() for g in blocked)
        for changes in (up, down, deleted):  # leave clashing files alone until renamed
            changes[:] = [c for c in changes if not any(
                c.path.casefold() == t or c.path.casefold().startswith(t + "/") for t in tops)]
            changes.sort(key=lambda c: c.path.lower())
        return {"up": up, "down": down, "deleted": deleted, "clashes": clashes,
                "cloud_time": cloud_time}

    def _deleted(self, pair, local, remote):
        """Files both sides had at the last two-way sync, now gone from one.

        If the remaining copy has changed since, sync restores it instead.
        """
        out = []
        for listing, here, gone, side in (("path2", remote, local, "remote"),
                                          ("path1", local, remote, "local")):
            for path, (size, mtime) in self._last_sync(pair, listing).items():
                if path in here and path not in gone:
                    now = here[path]
                    if now[0] == size and abs(now[1] - mtime) <= MTIME_SLACK:
                        out.append(Change("delete", side, path, size))
        return sorted(out, key=lambda c: c.path.lower())

    def _last_sync(self, pair, which):
        files = {}
        for name in self._state_dir(pair).glob(f"*.{which}.lst"):
            for line in name.read_text(errors="replace").splitlines():
                m = re.match(r'^-\s+(\d+) \S+ \S+ (\S+) (".*")$', line)
                if m:
                    when = datetime.strptime(re.sub(r"(\.\d{6})\d*", r"\1", m[2]),
                                             "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
                    files[ast.literal_eval(m[3])] = (int(m[1]), when)
        return files

    @staticmethod
    def _differs(path, local, remote, up, down):
        delta = local[path][1] - remote[path][1]
        if delta >= -MTIME_SLACK:
            up.append(Change("replace", "remote", path, local[path][0]))
        if delta <= MTIME_SLACK:
            down.append(Change("replace", "local", path, remote[path][0]))

    def _same_content(self, pair, paths, local, remote, hash_type):
        """Same size, different date: hash the PC copy. Results are remembered."""
        cache_file = self.store.data / "cache" / f"{pair['id']}.json"
        try:
            cache = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            cache = {}
        key = {p: [local[p][0], local[p][1], remote[p][2]] for p in paths}
        todo = [p for p in paths if cache.get(p, [None])[:3] != key[p]]
        if todo:
            with self._file_list(todo) as listing:
                out = self._output(["hashsum", hash_type, "--files-from-raw", listing.name,
                                    pair["local"]])
            for line in out.splitlines():
                digest, _, path = line.partition("  ")
                if path in key:
                    cache[path] = [*key[path], digest == remote[path][2]]
        cache = {p: cache[p] for p in paths if p in cache}
        write_json(cache_file, cache)
        return {p for p, v in cache.items() if v[3]}

    @staticmethod
    def _file_list(paths):
        f = tempfile.NamedTemporaryFile("w", prefix="boofdrive-", suffix=".txt")
        f.write("\n".join(paths) + "\n")
        f.flush()
        return f

    # ── planning ──────────────────────────────────────────────────
    def plan(self, pair, action, max_age=0):
        """max_age only applies to the arrows, which never delete or overwrite newer
        files. A two-way sync always looks at both sides afresh."""
        if action in (UP, DOWN):
            return Plan(pair, action, self.check(pair, max_age)[action])
        return self._plan_sync(pair)

    def _state_dir(self, pair):
        return self.store.data / "bisync" / pair["id"]

    def _has_baseline(self, pair):
        d = self._state_dir(pair)
        return any(d.glob("*.path1.lst")) and any(d.glob("*.path2.lst"))

    def _bisync_args(self, pair, first, force):
        state = self._state_dir(pair)
        state.mkdir(parents=True, exist_ok=True)
        args = ["bisync", pair["local"], pair["remote"], "--workdir", str(state),
                "--conflict-resolve", "newer", "--conflict-loser", "num",
                "--conflict-suffix", "conflict", "--resilient", "--recover", "--max-lock", "2m",
                "--create-empty-src-dirs", "--max-delete", str(MAX_DELETE_PERCENT),
                *self._excludes()]
        if first:
            args += ["--resync", "--resync-mode", "newer"]
        elif force:
            args.append("--force")
        return args

    def _plan_sync(self, pair):
        self._need_local(pair)
        first = not self._has_baseline(pair)
        if not first:
            # An empty side almost always means an unmounted disk or a wrong path.
            if not os.listdir(pair["local"]):
                raise RcloneError("The folder on this PC is empty. Stopped, so the sync "
                                  "doesn't delete everything on the other side.")
            if not json.loads(self._output(["lsjson", pair["remote"]])):
                raise RcloneError("The remote folder is empty. Stopped, so the sync "
                                  "doesn't delete everything on this PC.")
        self._stop_on_clashes(pair)
        plan = Plan(pair, SYNC, first_sync=first)
        code, errors = self._dry_run(plan, force=False)
        safety = next((e for e in errors if "Safety abort" in e), None)
        if safety and not first:
            plan.changes, plan.big_change = [], safety
            code, errors = self._dry_run(plan, force=True)
        if self._cancel.is_set():
            raise Cancelled()
        if code:
            raise RcloneError(self._sync_failure(pair, errors))
        return plan

    def _sync_failure(self, pair, errors):
        text = " ".join(errors)
        if "resync" in text.lower():
            # rclone has lost track of the last sync. Start again with a merge.
            shutil.rmtree(self._state_dir(pair), ignore_errors=True)
            return (f"The two sides didn't match afterwards. First problem: {errors[0]}. "
                    "The next sync will merge both sides afresh, which deletes nothing. If it "
                    "stops here again, that file needs sorting out first.")
        return errors[0] if errors else "rclone failed without saying why"

    def _dry_run(self, plan, force):
        side, replaced = [None], set()
        undo = self.store.undo_paths(plan.pair, "preview")

        def on_entry(e):
            msg, path, skipped = e.get("msg", ""), e.get("object"), e.get("skipped")
            side[0] = self._section(msg) or side[0]
            size = max(e.get("size", 0), 0)
            if skipped == "move":
                replaced.add((side[0], path))
            elif skipped == "copy":
                kind = "replace" if (side[0], path) in replaced else "copy"
                plan.changes.append(Change(kind, side[0], path, size))
            elif skipped in ("move into backup dir", "delete"):
                plan.changes.append(Change("delete", side[0], path, size))
            elif skipped == "rename":
                plan.changes.append(Change("conflict", "both", path, size))

        return self._stream([*self._bisync_args(plan.pair, plan.first_sync, force), "--dry-run",
                             "--backup-dir1", undo["local"], "--backup-dir2", undo["remote"]],
                            on_entry)

    @staticmethod
    def _section(msg):
        """bisync announces which side it's about to change."""
        m = re.search(r"(?:Do queued copies to|Resync is copying files to)\s+-\s+Path([12])", msg)
        return m and {"1": "local", "2": "remote"}[m[1]]

    # ── doing it ──────────────────────────────────────────────────
    def execute(self, plan, on_progress=lambda stats: None):
        """Carry out a confirmed plan. Returns the finished history record."""
        run = self._execute(plan, on_progress)
        self._remember(plan, run)
        return run

    def _execute(self, plan, on_progress):
        pair, run_id = plan.pair, new_run_id()
        undo = self.store.undo_paths(pair, run_id)
        if plan.action == SYNC:
            steps = [(None, [*self._bisync_args(pair, plan.first_sync, bool(plan.big_change)),
                             "--backup-dir1", undo["local"], "--backup-dir2", undo["remote"]])]
            return self._run(run_id, pair, SYNC, steps, undo, on_progress)
        src, dst, side = ((pair["local"], pair["remote"], "remote") if plan.action == UP
                          else (pair["remote"], pair["local"], "local"))
        with self._file_list([c.path for c in plan.changes]) as listing:
            args = ["copy", src, dst, "--files-from-raw", listing.name, "--update",
                    "--backup-dir", undo[side]]
            if len(plan.changes) <= 500:
                args.append("--no-traverse")
            return self._run(run_id, pair, plan.action, [(side, args)], undo, on_progress)

    def undo(self, run, on_progress=lambda stats: None):
        """Put back everything a run deleted or replaced, on whichever side it was.

        Files the run added stay. Anything overwritten here is itself saved,
        so an undo can be undone.
        """
        pair = {"id": run["pair_id"], "name": run["name"],
                "local": run["local"], "remote": run["remote"]}
        self._need_local(pair)
        run_id = new_run_id()
        undo = self.store.undo_paths(pair, run_id)
        steps = [(side, ["copy", run["undo"][side]["path"], pair[side],
                         "--backup-dir", undo[side]])
                 for side in ("local", "remote") if (run.get("undo") or {}).get(side)]
        self._cloud_file(pair).unlink(missing_ok=True)
        record = self._run(run_id, pair, UNDO, steps, undo, on_progress)
        if record["status"] == "ok":
            run["undone"] = True
            self.store.save_run(run)
        return record

    def _run(self, run_id, pair, action, steps, undo, on_progress):
        run = {"id": run_id, "pair_id": pair["id"], "name": pair["name"],
               "local": pair["local"], "remote": pair["remote"], "action": action,
               "started": time.time(), "ended": None, "status": "running",
               "done": {}, "errors": [], "undo": {}, "undo_dirs": undo}
        self.store.save_run(run)  # before starting, so a crash leaves a trace
        with open(self.store.log_path(run_id), "w", buffering=1) as log:
            code, errors = 0, []
            for side, args in steps:
                where = [side]

                def on_entry(e):
                    where[0] = self._section(e.get("msg", "")) or where[0]
                    if "stats" in e:
                        on_progress(e["stats"])
                    self._record(run, log, where[0], e)
                try:
                    step_code, step_errors = self._stream(args, on_entry)
                except Cancelled:
                    break
                code, errors = code or step_code, errors + step_errors
        if self._cancel.is_set():
            run["status"] = "cancelled"
        elif code:
            run["status"] = "error"
            run["errors"] = ([self._sync_failure(pair, errors)] if action == SYNC else []) \
                + errors[:20]
            run["errors"] = list(dict.fromkeys(run["errors"])) or [f"rclone exit code {code}"]
        else:
            run["status"] = "ok"
        run["ended"] = time.time()
        self.store.save_run(run)
        self.measure_undo(run)
        return run

    @staticmethod
    def _record(run, log, side, e):
        msg, path = e.get("msg", ""), e.get("object")
        what = None
        if path and "Copied (" in msg:
            what = "copied"
        elif path and msg in ("Deleted", "Moved into backup dir"):
            what = "deleted"
        elif path and msg.startswith("Moved") and ".conflict" in msg:
            what = "conflict"
        stamp = time.strftime("%H:%M:%S")
        if what:
            key = "conflict" if what == "conflict" else f"{what}_{side}"
            run["done"][key] = run["done"].get(key, 0) + 1
            place = {"local": "on PC", "remote": "on cloud"}.get(side, "")
            label = "conflict, kept both" if what == "conflict" else f"{what} {place}"
            log.write(f"{stamp}  {label:<20}  {path}\n")
        elif e.get("level") in ("error", "critical", "fatal"):
            log.write(f"{stamp}  {'ERROR':<20}  {path + ': ' if path else ''}{msg}\n")

    # ── undo storage ──────────────────────────────────────────────
    def measure_undo(self, run):
        """Note what this run left in the undo folders, on each side."""
        for side, path in run.get("undo_dirs", {}).items():
            if side == "local" and not os.path.isdir(path):
                continue
            try:
                info = json.loads(self._quick(["size", "--json", path]))
            except (RcloneError, subprocess.TimeoutExpired) as err:
                if "not found" in str(err):
                    continue
                info = {"count": 1, "bytes": 0}  # can't tell: keep it on record
            if info["count"]:
                run["undo"][side] = {"path": path, "bytes": info["bytes"],
                                     "count": info["count"]}
        self.store.save_run(run)

    def housekeeping(self):
        """Apply the undo size/age limits, then the history age limit."""
        for stale, side in self.store.expired_undos():
            path = stale["undo"][side]["path"]
            parent, _, leaf = path.rpartition("/")
            # Only ever delete <undo folder>/<run id>, whatever the record says.
            if not RUN_ID.match(leaf) or not (
                    parent.endswith(UNDO_DIR) or parent == str(self.store.data / "undo")):
                continue
            try:
                self._quick(["purge", path])
            except (RcloneError, subprocess.TimeoutExpired) as err:
                if "not found" not in str(err):
                    continue
            fresh = next((r for r in self.store.runs() if r["id"] == stale["id"]), None)
            if fresh:
                fresh["undo"].pop(side, None)
                self.store.save_run(fresh)
        self.store.prune_history()
