#!/usr/bin/env python3
"""Start BoofDrive in the system tray. Running it again opens the panel."""
import signal
import sys

from boofdrive.ui import App, GLib

app = App()
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda: app.leave() or True)
sys.exit(app.run(sys.argv))
