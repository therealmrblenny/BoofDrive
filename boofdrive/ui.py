"""Tray icon, slide-up panel and dialogs."""
import os
import queue
import subprocess
import threading
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("XApp", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, XApp  # noqa: E402

from .engine import DOWN, SYNC, UNDO, UP, Cancelled, Engine  # noqa: E402
from .store import Store  # noqa: E402

APP_ID = "io.github.boofdrive"
WIDTH = 400
ICONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
NAMES = {UP: "Copy to cloud", DOWN: "Copy to PC", SYNC: "Two-way sync", UNDO: "Undo"}
STATUS = {"ok": "Done", "error": "Failed", "cancelled": "Cancelled",
          "interrupted": "Interrupted", "running": "Running"}
CSS = b"""
.boof-panel { background: @theme_bg_color; border: 1px solid @borders; border-radius: 8px; }
.boof-title { font-weight: bold; font-size: 115%; }
.boof-arrow { font-size: 130%; font-weight: bold; padding: 0 9px; }
.boof-name { font-weight: bold; }
.boof-error, .boof-minus { color: #ef5350; }
.boof-plus { color: #4caf50; }
.boof-ask { border: 1px solid @borders; border-radius: 6px; padding: 8px; }
.boof-warn { color: @warning_color; font-weight: bold; }
"""


def size_text(n):
    return GLib.format_size(max(int(n), 0))


def plural(n, word="file"):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def ago(t):
    mins = int((time.time() - t) / 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    return f"{mins // 60} h ago" if mins < 1440 else f"{mins // 1440} d ago"


def icon_path(name="boofdrive"):
    return os.path.join(ICONS, name + ".svg")


def label(text="", css=None, wrap=False, chars=60):
    w = Gtk.Label(label=text, xalign=0)
    if css:
        w.get_style_context().add_class(css)
    if wrap:
        w.set_line_wrap(True)
        w.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        w.set_max_width_chars(chars)
    else:
        w.set_ellipsize(Pango.EllipsizeMode.END)
    return w


def icon_button(icon, tip, on_click):
    b = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.BUTTON)
    b.set_tooltip_text(tip)
    b.get_accessible().set_name(tip)
    b.connect("clicked", lambda *_: on_click())
    return b


def arrow_button(text, tip, on_click):
    b = Gtk.Button(label=text, tooltip_text=tip)
    b.get_style_context().add_class("boof-arrow")
    b.get_accessible().set_name(tip)
    b.connect("clicked", lambda *_: on_click())
    return b


def text_view(text):
    view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                        left_margin=8, right_margin=8, top_margin=6, bottom_margin=6)
    view.get_buffer().set_text(text)
    scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True, shadow_type=Gtk.ShadowType.IN)
    scroll.add(view)
    return scroll


def margins(widget, n=12):
    for side in ("top", "bottom", "start", "end"):
        getattr(widget, f"set_margin_{side}")(n)
    return widget


def plan_lines(plan):
    """The summary, one line per kind of change: [(text, css class)]."""
    out = []
    for kind, side, text in (
            ("copy", "remote", "↑ {} to upload to the cloud"), ("copy", "local", "↓ {} to download to this PC"),
            ("replace", "remote", "↑ {} to update on the cloud"),
            ("replace", "local", "↓ {} to update on this PC"),
            ("delete", "remote", "✕ {} to delete from the cloud"),
            ("delete", "local", "✕ {} to delete from this PC")):
        items = [c for c in plan.changes if (c.kind, c.side) == (kind, side)]
        if items:
            total = size_text(sum(c.size for c in items))
            out.append((f"{text.format(plural(len(items)))} ({total})",
                        "boof-minus" if kind == "delete" else "boof-plus"))
    if n := plan.count("conflict"):
        out.append((f"⚠ {plural(n)} changed on both sides: newest keeps the name, "
                    "the other is kept as “.conflict”", "boof-warn"))
    return out


def change_list(changes, limit=3000):
    mark = {"copy": "new", "replace": "update", "delete": "DELETE", "conflict": "CONFLICT"}
    place = {"local": "on PC", "remote": "on cloud", "both": ""}
    order = {"delete": 0, "conflict": 1, "replace": 2, "copy": 3}
    rows = sorted(changes, key=lambda c: (order[c.kind], c.side, c.path.lower()))
    text = "\n".join(f"{mark[c.kind]:<8} {place[c.side]:<8}  {c.path}" for c in rows[:limit])
    return text + (f"\n… and {len(rows) - limit:,} more" if len(rows) > limit else "")


def status_lines(r):
    """Coloured lines under a folder: green is extra or changed, red is to be deleted."""
    gone = {(c.side, c.path) for c in r["deleted"]}
    out = []
    for key, where, hint in (("up", "this PC", "↑ to upload"),
                             ("down", "the cloud", "↓ to download")):
        # A file waiting to be deleted from the cloud also shows up as "extra" there.
        side = "local" if key == "up" else "remote"
        items = [c for c in r[key] if (side, c.path) not in gone]
        if items:
            out.append((f"+ {plural(len(items))} new or changed on {where} ({hint})", "boof-plus"))
    for side, here, there in (("remote", "this PC", "the cloud"), ("local", "the cloud", "this PC")):
        if n := sum(1 for c in r["deleted"] if c.side == side):
            out.append((f"− {plural(n)} deleted on {here}: two-way sync will delete "
                        f"{'it' if n == 1 else 'them'} from {there}", "boof-minus"))
    for group in r["clashes"][:3]:
        out.append(("⚠ Names differ only by upper/lower case. Rename one, or delete it if "
                    "it's an empty folder; two-way sync waits until then: " + ", ".join(group), "boof-warn"))
    if len(r["clashes"]) > 3:
        out.append((f"⚠ …and {len(r['clashes']) - 3} more like that", "boof-warn"))
    return out


class Approval(Gtk.Box):
    """The one question asked per transfer, shown under its folder."""

    def __init__(self, app, plan):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.get_style_context().add_class("boof-ask")
        config = app.store.config
        add = lambda text, css=None: self.pack_start(label(text, css, True, 46), False, False, 0)
        add(f"{NAMES[plan.action]}: OK to go ahead?", "boof-name")
        if plan.first_sync:
            add("First sync: merges both sides and deletes nothing. "
                "If a file differs, the newest version wins.")
        if plan.big_change:
            add("⚠ This changes or deletes an unusually large share of the folder. "
                "Check the files first.", "boof-warn")
        for text, css in plan_lines(plan):
            add(text, css)
        saved = plan.bytes("delete", "replace")
        if saved:
            note = f"Replaced and deleted files can be undone for {config['undo_days']} days."
            if saved > config["undo_max_gb"] * 1024 ** 3:
                note += (f" That's about {size_text(saved)}, over your {config['undo_max_gb']} GB "
                         "limit, so older undos will be cleared.")
            add(note)
        row = Gtk.Box(spacing=6)
        deletes = plan.count("delete")
        files = Gtk.Button(label="Show files")
        files.connect("clicked", lambda *_: TextWindow(
            app, f"{NAMES[plan.action]}: {plan.pair['name']}", change_list(plan.changes)))
        self.no = Gtk.Button(label="Cancel")
        self.no.connect("clicked", lambda *_: app.finish(plan.pair))
        self.yes = Gtk.Button(label=f"Go ahead, delete {deletes:,}" if deletes else "Go ahead")
        self.yes.get_style_context().add_class("destructive-action" if deletes else "suggested-action")
        self.yes.connect("clicked", lambda *_: app.transfer(plan))
        row.pack_start(files, False, False, 0)
        row.pack_end(self.yes, False, False, 0)
        row.pack_end(self.no, False, False, 0)
        self.pack_start(row, False, False, 0)


class Row(Gtk.Box):
    """One folder pair."""

    def __init__(self, app, pair):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.app, self.pair = app, pair
        margins(self, 10)
        top = Gtk.Box(spacing=4)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        words.pack_start(label(pair["name"], "boof-name"), False, False, 0)
        self.status = label("Not checked yet")
        words.pack_start(self.status, False, False, 0)
        words.set_tooltip_text(f"{pair['local']}\n{pair['remote']}")
        top.pack_start(words, True, True, 0)
        self.buttons = [
            arrow_button("↑", "Copy new and changed files to the cloud (never deletes)",
                        lambda: app.start(pair, UP)),
            arrow_button("↓", "Copy new and changed files to this PC (never deletes)",
                        lambda: app.start(pair, DOWN)),
            icon_button("emblem-synchronizing-symbolic", "Two-way sync (carries deletions across)",
                        lambda: app.start(pair, SYNC))]
        for b in self.buttons:
            b.set_valign(Gtk.Align.CENTER)
            top.pack_start(b, False, False, 0)
        menu = Gtk.Menu()
        for text, act in (("Check now", lambda: app.check(pair)),
                          ("Show differences", self.show_differences),
                          ("Open folder", lambda: subprocess.Popen(["xdg-open", pair["local"]])),
                          ("Remove from list…", lambda: app.remove(pair))):
            item = Gtk.MenuItem(label=text)
            item.connect("activate", lambda _, a=act: a())
            menu.append(item)
        menu.show_all()
        more = Gtk.MenuButton(popup=menu, valign=Gtk.Align.CENTER, tooltip_text="More")
        more.set_image(Gtk.Image.new_from_icon_name("view-more-symbolic", Gtk.IconSize.BUTTON))
        top.pack_start(more, False, False, 0)
        self.pack_start(top, False, False, 0)

        self.work = Gtk.Box(spacing=6, no_show_all=True)
        self.bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
        self.stop = Gtk.Button(label="Cancel")
        self.stop.connect("clicked", lambda *_: app.cancel(pair))
        self.work.pack_start(self.bar, True, True, 0)
        self.work.pack_start(self.stop, False, False, 0)
        self.bar.show()
        self.stop.show()
        self.pack_start(self.work, False, False, 0)
        self.extra = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.pack_start(self.extra, False, False, 0)
        self.shown = None
        self.refresh()

    def show_extra(self, key, build):
        """Rebuild the area under the folder only when its content changes."""
        if key == self.shown:
            return
        self.shown = key
        for w in self.extra.get_children():
            w.destroy()
        for w in build():
            self.extra.pack_start(w, False, False, 0)
        self.extra.show_all()

    def show_differences(self):
        r = self.app.results.get(self.pair["id"])
        if not r or "up" not in r:
            return self.app.check(self.pair)
        TextWindow(self.app, f"{self.pair['name']}: differences",
                   change_list(r["up"] + r["down"]) or "No differences.")

    def refresh(self):
        pid = self.pair["id"]
        state = self.app.busy.get(pid)
        for b in self.buttons:
            b.set_sensitive(state is None)
        plan = state.get("plan") if state else None
        self.work.set_visible(state is not None and plan is None)
        self.status.get_style_context().remove_class("boof-error")
        self.status.set_tooltip_text(None)
        note = self.app.notes.get(pid)
        r = self.app.results.get(pid)
        if plan:
            self.show_extra(id(plan), lambda: [Approval(self.app, plan)])
        else:
            lines = [note] if note else []
            if state is None and r and "up" in r:
                lines = lines + status_lines(r)
            self.show_extra(tuple(lines), lambda: [label(t, css, True, 46) for t, css in lines])
        if state is not None:
            self.status.set_text(state["text"])
            if plan:
                return
            if state.get("fraction") is None:
                self.bar.pulse()
            else:
                self.bar.set_fraction(state["fraction"])
            return
        if not r:
            return self.status.set_text("Not checked yet")
        if "error" in r:
            self.status.set_text(r["error"])
            self.status.set_tooltip_text(r["error"])
            self.status.get_style_context().add_class("boof-error")
            return
        up, down = len(r["up"]), len(r["down"])
        text = f"↑ {up:,}   ↓ {down:,}" if up or down or r["clashes"] else "✓ In sync"
        self.status.set_text(f"{text}  ·  cloud checked {ago(r['cloud_time'])}")


class Panel(Gtk.Window):
    """The bit that slides out of the tray."""

    def __init__(self, app):
        super().__init__(type=Gtk.WindowType.TOPLEVEL, decorated=False, resizable=False,
                         skip_taskbar_hint=True, skip_pager_hint=True, title="BoofDrive",
                         type_hint=Gdk.WindowTypeHint.POPUP_MENU)
        self.app, self.rows, self.hidden_at, self.anchor = app, {}, 0, None
        self.placed_height, self.target = 0, None
        self.connect("configure-event", self.on_configure)
        self.set_keep_above(True)
        visual = self.get_screen().get_rgba_visual()
        if visual:
            self.set_visual(visual)
            self.set_app_paintable(True)
        self.slider = Gtk.Revealer(transition_duration=180, valign=Gtk.Align.END)
        self.add(self.slider)
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.get_style_context().add_class("boof-panel")
        self.slider.add(self.box)

        head = margins(Gtk.Box(spacing=4), 10)
        head.pack_start(label("BoofDrive", "boof-title"), True, True, 0)
        for icon, tip, act in (
                ("list-add-symbolic", "Add folder", lambda: AddWindow(app)),
                ("view-refresh-symbolic", "Check all folders", app.check_all),
                ("document-open-recent-symbolic", "History and undo", lambda: HistoryWindow(app)),
                ("emblem-system-symbolic", "Settings", lambda: SettingsWindow(app))):
            head.pack_start(icon_button(icon, tip, act), False, False, 0)
        self.box.pack_start(head, False, False, 0)
        self.box.pack_start(Gtk.Separator(), False, False, 0)
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         propagate_natural_height=True, max_content_height=640)
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.scroll.add(self.list)
        self.box.pack_start(self.scroll, True, True, 0)
        self.connect("focus-out-event", lambda *_: self.dismiss())
        self.connect("key-press-event", lambda _, e: e.keyval == Gdk.KEY_Escape and self.dismiss())
        self.connect("delete-event", lambda *_: self.dismiss() or True)
        self.rebuild()

    def rebuild(self):
        for child in self.list.get_children():
            child.destroy()
        self.rows = {}
        for pair in self.app.store.pairs:
            if self.rows:
                self.list.pack_start(Gtk.Separator(), False, False, 0)
            self.rows[pair["id"]] = row = Row(self.app, pair)
            self.list.pack_start(row, False, False, 0)
        if not self.rows:
            empty = margins(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10), 24)
            empty.pack_start(Gtk.Label(label="No folders yet."), False, False, 0)
            add = Gtk.Button(label="Add a folder", halign=Gtk.Align.CENTER)
            add.connect("clicked", lambda *_: AddWindow(self.app))
            empty.pack_start(add, False, False, 0)
            self.list.pack_start(empty, False, False, 0)
        self.box.show_all()
        if self.get_visible():
            self.place()

    def refresh(self):
        for row in self.rows.values():
            row.refresh()
        # Progress bars change our height: stay attached to the screen edge.
        if self.get_visible() and self.natural_height() != self.placed_height:
            self.place()

    def natural_height(self):
        return max(self.box.get_preferred_height_for_width(WIDTH)[1], 80)

    def place(self):
        self.box.set_size_request(WIDTH, -1)
        self.placed_height = height = self.natural_height()
        self.set_size_request(WIDTH, height)
        self.resize(WIDTH, height)
        x, y, edge = self.anchor
        display = self.get_display()
        area = display.get_monitor_at_point(x, y).get_workarea()
        left = min(max(x - WIDTH // 2, area.x + 6), area.x + area.width - WIDTH - 6)
        top = area.y + 6 if edge == Gtk.PositionType.TOP else area.y + area.height - height - 6
        self.target = (left, max(top, area.y))
        self.move(*self.target)

    def on_configure(self, _window, event):
        # A move sent with a resize is judged at the old size and may be pushed
        # off target, so repeat it (once) when the new size has arrived.
        if self.target and event.height == self.placed_height:
            target, self.target = self.target, None
            GLib.idle_add(lambda: self.move(*target) and False)
        return False

    def toggle(self, x, y, edge, when=0):
        # Clicking the icon also takes focus away, which has just hidden us.
        if self.get_visible() or time.time() - self.hidden_at < 0.3:
            return self.dismiss()
        self.anchor = (x, y, edge)
        top = edge == Gtk.PositionType.TOP
        self.slider.set_valign(Gtk.Align.START if top else Gtk.Align.END)
        self.slider.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN if top
                                        else Gtk.RevealerTransitionType.SLIDE_UP)
        self.refresh()
        self.slider.show()
        self.place()
        self.show()
        self.place()
        self.present_with_time(when or Gdk.CURRENT_TIME)
        self.slider.set_reveal_child(True)
        self.app.seen()
        self.app.check_stale()

    def dismiss(self):
        if self.get_visible():
            self.hidden_at = time.time()
            self.hide()
            self.slider.set_reveal_child(False)


class Window(Gtk.Window):
    """Ordinary dialog-ish window: Escape closes it."""

    def __init__(self, app, title, w=560, h=-1):
        super().__init__(title=title, application=app, window_position=Gtk.WindowPosition.CENTER)
        self.set_icon_from_file(icon_path())
        self.app = app
        self.set_default_size(w, h)
        self.body = margins(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10))
        self.add(self.body)
        self.connect("key-press-event",
                     lambda _, e: e.keyval == Gdk.KEY_Escape and (self.close() or True))

    def buttons(self, *specs):
        row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        made = []
        for text, css, act in specs:
            b = Gtk.Button(label=text)
            if css:
                b.get_style_context().add_class(css)
            b.connect("clicked", lambda _, a=act: a())
            row.pack_start(b, False, False, 0)
            made.append(b)
        self.body.pack_end(row, False, False, 0)
        return made


class TextWindow(Window):
    def __init__(self, app, title, text):
        super().__init__(app, title, 720, 480)
        self.body.pack_start(text_view(text), True, True, 0)
        self.show_all()


class HistoryWindow(Window):
    def __init__(self, app):
        super().__init__(app, "BoofDrive history", 760, 520)
        self.model = Gtk.ListStore(str, str, str, str, str)
        self.view = Gtk.TreeView(model=self.model)
        for i, title in enumerate(("When", "Folder", "Action", "Result")):
            cell = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END if i == 3 else 0)
            col = Gtk.TreeViewColumn(title, cell, text=i)
            col.set_expand(i == 3)
            self.view.append_column(col)
        self.view.get_selection().connect("changed", lambda *_: self.select())
        scroll = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN)
        scroll.add(self.view)
        self.detail = Gtk.Box()
        panes = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, position=210)
        panes.pack1(scroll, True, False)
        panes.pack2(self.detail, True, False)
        self.body.pack_start(panes, True, True, 0)
        self.undo_note = label(wrap=True)
        self.body.pack_start(self.undo_note, False, False, 0)
        self.undo_btn, _ = self.buttons(("Undo this…", None, self.undo), ("Close", None, self.close))
        app.history_windows.append(self)
        self.connect("destroy", lambda *_: app.history_windows.remove(self))
        self.reload()
        self.show_all()

    def reload(self):
        keep = self.current()
        self.runs = {r["id"]: r for r in self.app.store.runs()}
        self.model.clear()
        for r in self.runs.values():
            self.model.append((time.strftime("%a %d %b  %H:%M", time.localtime(r["started"])),
                               r["name"], NAMES[r["action"]], run_summary(r), r["id"]))
        for row in self.model:
            if keep is None or row[4] == keep["id"]:
                self.view.get_selection().select_iter(row.iter)
                break
        self.select()

    def current(self):
        model, it = self.view.get_selection().get_selected()
        return self.runs.get(model[it][4]) if it else None

    def select(self):
        for w in self.detail.get_children():
            w.destroy()
        run = self.current()
        text = "Nothing here yet."
        can_undo = bool(run and run["undo"] and not run.get("undone") and run["status"] != "running")
        note = ""
        if run:
            try:
                text = self.app.store.log_path(run["id"]).read_text()
            except OSError:
                text = ""
            text = "\n".join(f"ERROR  {e}" for e in run["errors"]) + ("\n\n" if run["errors"] else "") + text
            text = text.strip() or "No files were changed."
            if can_undo:
                count = sum(u["count"] for u in run["undo"].values())
                size = sum(u["bytes"] for u in run["undo"].values())
                note = f"Undo puts back {plural(count)} this run replaced or deleted ({size_text(size)})."
            elif run.get("undone"):
                note = "Already undone."
        self.undo_note.set_text(note)
        self.undo_btn.set_sensitive(can_undo)
        self.detail.pack_start(text_view(text), True, True, 0)
        self.detail.show_all()

    def undo(self):
        run = self.current()
        count = sum(u["count"] for u in run["undo"].values())
        if self.app.ask(self, f"Put back {plural(count)}?",
                        "Files go back to the side they were deleted from or replaced on. "
                        "Files the run added are left alone.", "Undo"):
            self.app.undo(run)


def run_summary(r):
    d = r["done"]
    bits = [f"{sign}{d[k]:,}" + word for k, sign, word in (
        ("copied_remote", "↑ ", ""), ("copied_local", "↓ ", ""),
        ("deleted_remote", "", " deleted on cloud"), ("deleted_local", "", " deleted on PC"),
        ("conflict", "", " conflict" + ("" if d.get("conflict") == 1 else "s"))) if d.get(k)]
    text = STATUS[r["status"]] + (": " + ", ".join(bits) if bits else "")
    return text + (" (undone)" if r.get("undone") else "")


class SettingsWindow(Window):
    def __init__(self, app):
        super().__init__(app, "BoofDrive settings", 420)
        grid = Gtk.Grid(row_spacing=10, column_spacing=12)
        self.spins = {}
        for i, (key, text, low, high) in enumerate((
                ("undo_days", "Keep undo files for (days)", 1, 90),
                ("undo_max_gb", "Undo size limit, each side (GB)", 1, 500),
                ("history_days", "Keep history for (days)", 1, 90),
                ("auto_check_minutes", "Re-read the cloud after (minutes)", 1, 1440))):
            spin = Gtk.SpinButton.new_with_range(low, high, 1)
            spin.set_value(app.store.config[key])
            text = label(text)
            text.set_hexpand(True)
            grid.attach(text, 0, i, 1, 1)
            grid.attach(spin, 1, i, 1, 1)
            self.spins[key] = spin
        self.login = Gtk.CheckButton(label="Start BoofDrive when I log in",
                                     active=app.store.starts_at_login())
        self.body.pack_start(self.login, False, False, 0)
        self.body.pack_start(grid, False, False, 0)
        self.body.pack_start(label("The most recent undo is always kept, even if it's over the "
                                   "limit. Undo files on the cloud use your OneDrive space.",
                                   wrap=True), False, False, 0)
        self.buttons(("Cancel", None, self.close), ("Save", "suggested-action", self.save))
        self.show_all()

    def save(self):
        for key, spin in self.spins.items():
            self.app.store.config[key] = spin.get_value_as_int()
        self.app.store.save()
        self.app.store.set_start_at_login(self.login.get_active())
        self.close()


class AddWindow(Window):
    def __init__(self, app):
        super().__init__(app, "Add folder", 540)
        grid = Gtk.Grid(row_spacing=10, column_spacing=10)
        self.local, self.remote, self.name = (Gtk.Entry(hexpand=True) for _ in range(3))
        self.local.set_placeholder_text("/home/you/Folder")
        self.remote.set_placeholder_text("OneDrive:Folder")
        for i, (text, entry, browse) in enumerate((
                ("On this PC", self.local, self.browse_local),
                ("On the cloud", self.remote, lambda: RemotePicker(app, self)),
                ("Name", self.name, None))):
            grid.attach(label(text), 0, i, 1, 1)
            grid.attach(entry, 1, i, 1, 1)
            entry.connect("changed", lambda *_: self.validate())
            if browse:
                b = Gtk.Button(label="Browse…")
                b.connect("clicked", lambda _, a=browse: a())
                grid.attach(b, 2, i, 1, 1)
        self.body.pack_start(grid, False, False, 0)
        self.body.pack_start(label("Type a new name on either side to create that folder.",
                                   wrap=True), False, False, 0)
        self.note = label(wrap=True)
        self.body.pack_start(self.note, False, False, 0)
        _, self.ok = self.buttons(("Cancel", None, self.close),
                                  ("Add folder", "suggested-action", self.add_it))
        self.validate()
        self.show_all()

    def values(self):
        local = self.local.get_text().strip()
        local = os.path.normpath(os.path.expanduser(local)) if local else ""
        name, sep, path = self.remote.get_text().strip().partition(":")
        remote = name + sep + path.strip("/")
        return self.name.get_text().strip() or os.path.basename(local), local, remote

    def validate(self):
        _, local, remote = self.values()
        self.name.set_placeholder_text(os.path.basename(local))
        error, warning = self.app.store.pair_problem(local, remote)
        self.ok.set_sensitive(not error)
        started = bool(local and remote)
        self.note.set_text((error if started else "") or warning or "")

    def browse_local(self):
        d = Gtk.FileChooserNative.new("Folder on this PC", self,
                                      Gtk.FileChooserAction.SELECT_FOLDER, None, None)
        d.set_create_folders(True)
        if d.run() == Gtk.ResponseType.ACCEPT:
            self.local.set_text(d.get_filename())
        d.destroy()

    def add_it(self):
        name, local, remote = self.values()
        self.ok.set_sensitive(False)
        self.note.set_text("Setting up…")

        def work():
            os.makedirs(local, exist_ok=True)
            self.app.engine.make_remote_dir(remote)  # harmless if it exists

        def done(_, error):
            if error:
                self.ok.set_sensitive(True)
                return self.note.set_text(str(error))
            pair = self.app.store.add_pair(name, local, remote)
            self.app.panel.rebuild()
            self.app.check(pair)
            self.close()
        self.app.background(work, done)


class RemotePicker(Window):
    """Browse remote folders, loading each level only when it's opened."""

    def __init__(self, app, parent):
        super().__init__(app, "Folder on the cloud", 420, 460)
        self.parent_window = parent
        self.set_transient_for(parent)
        self.set_modal(True)
        self.model = Gtk.TreeStore(str, str, bool)  # name, full path, loaded
        self.view = Gtk.TreeView(model=self.model, headers_visible=False)
        self.view.append_column(Gtk.TreeViewColumn("", Gtk.CellRendererText(), text=0))
        self.view.connect("row-expanded", lambda _, it, __: self.load(it))
        self.view.connect("row-activated", lambda *_: self.choose())
        scroll = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN)
        scroll.add(self.view)
        self.body.pack_start(scroll, True, True, 0)
        self.note = label("Loading…", wrap=True)
        self.body.pack_start(self.note, False, False, 0)
        self.buttons(("Cancel", None, self.close), ("Choose", "suggested-action", self.choose))
        self.show_all()

        def done(names, error):
            self.note.set_text(str(error or ""))
            for name in names or []:
                self.add_node(None, name, name)
            if names and len(names) == 1:
                self.view.expand_row(Gtk.TreePath.new_first(), False)
        app.background(app.engine.remotes, done)

    def add_node(self, parent, name, path):
        node = self.model.append(parent, (name, path, False))
        self.model.append(node, ("Loading…", "", True))

    def load(self, it):
        if self.model[it][2]:
            return
        self.model[it][2] = True
        ref = Gtk.TreeRowReference.new(self.model, self.model.get_path(it))
        path = self.model[it][1]

        def done(names, error):
            if not ref.valid():
                return
            node = self.model.get_iter(ref.get_path())
            waiting = self.model.iter_children(node)
            for name in names or []:
                self.add_node(node, name, path + ("" if path.endswith(":") else "/") + name)
            if names:
                self.model.remove(waiting)
            else:
                self.model[waiting][0] = f"({error or 'no folders inside'})"
        self.app.background(lambda: self.app.engine.remote_dirs(path), done)

    def choose(self):
        model, it = self.view.get_selection().get_selected()
        if it and model[it][1]:
            self.parent_window.remote.set_text(model[it][1])
            self.close()


class App(Gtk.Application):
    def __init__(self, engine=None, tray=True, app_id=APP_ID):
        super().__init__(application_id=app_id, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.engine = engine
        self.tray = tray
        self.busy, self.results, self.history_windows = {}, {}, []
        self.notes = {}       # pair id -> (text, css): outcome of the last action
        self.unseen = set()   # pair ids with a problem not looked at yet
        self.jobs, self.current, self.panel, self.icon = queue.Queue(), None, None, None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.hold()
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.engine = self.engine or Engine(Store())
        self.store = self.engine.store
        self.panel = Panel(self)
        if self.tray:
            self.make_icon()
        cut_off = self.store.mark_interrupted()
        for run in cut_off:
            self.note({"id": run["pair_id"]}, f"{NAMES[run['action']]} was interrupted. "
                      "Run it again to finish.", bad=True)
        threading.Thread(target=self.worker, daemon=True).start()
        self.put(None, "tidy", lambda: ([self.engine.measure_undo(r) for r in cut_off],
                                        self.engine.housekeeping()), lambda *_: None)
        GLib.timeout_add(500, self.tick)

    def do_activate(self):
        # First launch just sits in the tray; launching again opens the panel.
        if getattr(self, "launched", False):
            seat = Gdk.Display.get_default().get_default_seat()
            _, x, y = seat.get_pointer().get_position()
            self.panel.toggle(x, y, Gtk.PositionType.BOTTOM)
        self.launched = True

    def make_icon(self):
        self.icon = XApp.StatusIcon(name="boofdrive")
        self.icon.set_icon_name(icon_path())
        self.icon.set_tooltip_text("BoofDrive")
        self.icon.connect("button-release-event", self.on_icon)
        menu = Gtk.Menu()
        for text, act in (("Check all folders", self.check_all),
                          ("History and undo", lambda: HistoryWindow(self)),
                          ("Settings", lambda: SettingsWindow(self)),
                          ("Quit", self.leave)):
            item = Gtk.MenuItem(label=text)
            item.connect("activate", lambda _, a=act: a())
            menu.append(item)
        menu.show_all()
        self.icon.set_secondary_menu(menu)

    def on_icon(self, _icon, x, y, button, when, edge):
        if button == 1:
            self.panel.toggle(x, y, edge, when)

    # ── small helpers ─────────────────────────────────────────────
    def note(self, pair, text, bad=False):
        """Show an outcome under its folder. Problems also flag the tray icon."""
        self.notes[pair["id"]] = (text, "boof-error" if bad else None)
        if bad and not self.panel.get_visible():
            self.unseen.add(pair["id"])
        self.update()

    def seen(self):
        self.unseen.clear()
        self.update()

    def ask(self, parent, title, body, yes):
        d = Gtk.MessageDialog(transient_for=parent, modal=True, text=title, secondary_text=body,
                              message_type=Gtk.MessageType.QUESTION)
        d.add_buttons("Cancel", Gtk.ResponseType.CANCEL, yes, Gtk.ResponseType.OK)
        answer = d.run() == Gtk.ResponseType.OK
        d.destroy()
        return answer

    def background(self, work, done):
        """Run work() off the UI thread, then done(result, error) on it."""
        def run():
            try:
                result, error = work(), None
            except Exception as err:  # shown to the user by done()
                result, error = None, err
            GLib.idle_add(lambda: done(result, error) and False)
        threading.Thread(target=run, daemon=True).start()

    # ── job queue: one rclone job at a time ───────────────────────
    def put(self, pair, text, work, done):
        if pair:
            if pair["id"] in self.busy:
                return
            self.busy[pair["id"]] = {"text": "Waiting…", "cancelled": False}
        self.jobs.put((pair, text, work, done))
        self.update()

    def worker(self):
        while True:
            pair, text, work, done = self.jobs.get()
            state = self.busy.get(pair["id"]) if pair else None
            self.engine.reset_cancel()
            self.current = pair and pair["id"]
            try:
                if state and state["cancelled"]:
                    raise Cancelled()
                if state:
                    state["text"] = text
                result, error = work(), None
            except Exception as err:  # shown on the folder's row
                result, error = None, err
            self.current = None
            GLib.idle_add(lambda d=done, r=result, e=error: d(r, e) and False)

    def tick(self):
        if self.panel.get_visible():
            self.panel.refresh()
        return True

    def update(self):
        self.panel.refresh()
        if self.icon:
            asking = any(s.get("plan") for s in self.busy.values())
            name = ("boofdrive-alert" if asking or self.unseen
                    else "boofdrive-busy" if self.busy else "boofdrive")
            self.icon.set_icon_name(icon_path(name))
            self.icon.set_tooltip_text("BoofDrive: waiting for your OK" if asking else "BoofDrive")

    def finish(self, pair, **result):
        self.busy.pop(pair["id"], None)
        if result:
            self.results[pair["id"]] = {"time": time.time(), **result}
        self.update()

    def fail(self, pair, error):
        if isinstance(error, Cancelled):
            return self.finish(pair)
        self.finish(pair, error=str(error))

    def cancel(self, pair):
        state = self.busy.get(pair["id"])
        if state:
            state.update(cancelled=True, text="Cancelling…")
            if self.current == pair["id"]:
                self.engine.cancel()

    # ── actions ───────────────────────────────────────────────────
    def max_age(self):
        return self.store.config["auto_check_minutes"] * 60

    def check(self, pair, max_age=0):
        def done(r, error):
            self.fail(pair, error) if error else self.finish(pair, **r)
        self.put(pair, "Checking…", lambda: self.engine.check(pair, max_age), done)

    def check_all(self):
        for pair in self.store.pairs:
            self.check(pair)

    def check_stale(self):
        """On opening: re-read the PC (quick), and the cloud only if it's due."""
        for pair in self.store.pairs:
            if self.results.get(pair["id"], {"time": 0})["time"] < time.time() - 60:
                self.check(pair, self.max_age())

    def start(self, pair, action):
        def done(plan, error):
            if error:
                self.fail(pair, error)
                if not isinstance(error, Cancelled):
                    self.note(pair, f"{NAMES[action]} stopped, nothing was changed: {error}", True)
            elif not plan.changes and not plan.first_sync:
                self.finish(pair)
                self.note(pair, f"{NAMES[action]}: nothing to do.")
            else:
                self.busy[pair["id"]].update(text="Waiting for your OK", plan=plan)
                self.update()
        self.notes.pop(pair["id"], None)
        self.put(pair, "Working out changes…", lambda: self.engine.plan(pair, action, self.max_age()), done)

    def transfer(self, plan):
        self.run_job(plan.pair, NAMES[plan.action],
                     lambda progress: self.engine.execute(plan, progress))

    def undo(self, run):
        pair = next((p for p in self.store.pairs if p["id"] == run["pair_id"]),
                    {"id": run["pair_id"], "name": run["name"]})
        if pair["id"] in self.busy:
            return self.note(pair, "Undo not started: this folder is busy.", True)
        self.run_job(pair, "Undoing", lambda progress: self.engine.undo(run, progress))

    def run_job(self, pair, title, work):
        self.busy.pop(pair["id"], None)

        def progress(s):
            state = self.busy.get(pair["id"])
            if state and not state["cancelled"]:
                total = s.get("totalBytes") or 0
                state["fraction"] = min(s["bytes"] / total, 1) if total else None
                state["text"] = (f"{title}: {s['transfers']:,} of {s['totalTransfers']:,} · "
                                 f"{size_text(s.get('speed') or 0)}/s")

        def done(run, error):
            for w in list(self.history_windows):
                w.reload()
            if error:
                return self.fail(pair, error)
            text = f"{NAMES[run['action']]}: {run_summary(run)}"
            self.note(pair, text + (f". {run['errors'][0]}" if run["errors"] else ""),
                      bool(run["errors"]))
            self.finish(pair, **({"error": run["errors"][0]} if run["errors"] else {}))
            self.put(None, "tidy", self.engine.housekeeping, lambda *_: None)
            if not run["errors"] and pair in self.store.pairs:
                self.check(pair, self.max_age())
        self.put(pair, title + "…", lambda: work(progress), done)

    def remove(self, pair):
        if pair["id"] in self.busy:
            return self.note(pair, "Not removed: cancel the current job first.", True)
        if self.ask(None, f"Remove “{pair['name']}” from the list?",
                    "Your files stay where they are, on both sides.", "Remove"):
            self.store.remove_pair(pair["id"])
            for d in (self.results, self.notes):
                d.pop(pair["id"], None)
            self.unseen.discard(pair["id"])
            self.panel.rebuild()

    def leave(self):
        if self.current and not self.ask(None, "A job is still running. Stop it and quit?",
                                         "You can run it again later.", "Stop and quit"):
            return
        self.engine.cancel()
        if self.current:
            deadline = time.time() + 15
            while self.current and time.time() < deadline:
                time.sleep(0.1)
        self.quit()
