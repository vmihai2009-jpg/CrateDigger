"""The two things CrateDigger depends on, shown at the top of Settings: Nicotine+ and the virus scanner."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QGroupBox, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from ..core.security import SIG_DB_STALE_DAYS, engine_info
from . import theme
from .common import hbox, open_path


def bridge_summary(svc) -> tuple[str, str]:
    """(colour, text) for the Soulseek connection."""
    st = svc.bridge.status()
    if st.installed and svc.bridge.plugin_outdated():
        return theme.WARN, "The Nicotine+ plugin needs an update"
    return theme.OK if st.logged_in else theme.WARN if st.installed else theme.BAD, st.message


def av_summary() -> tuple[str, str]:
    ei = engine_info()
    stale = ei.db_age_days is not None and ei.db_age_days > SIG_DB_STALE_DAYS
    return theme.BAD if not ei.available else theme.WARN if stale else theme.OK, ei.message


class ConnectionsBox(QWidget):
    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self.svc = svc
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        def text(muted=False):
            w = QLabel()
            w.setTextFormat(Qt.RichText)
            w.setWordWrap(True)
            if muted:
                w.setObjectName("muted")
            return w
        g = QGroupBox("Soulseek connection (through Nicotine+)")
        lay = QVBoxLayout(g)
        self.state, self.help = text(), text(True)
        self.install_btn = QPushButton("Install plugin")
        self.install_btn.clicked.connect(self.install_plugin)
        open_btn = QPushButton("Open Nicotine+")
        open_btn.clicked.connect(lambda: open_path("/Applications/Nicotine+.app"))
        lay.addWidget(self.state)
        lay.addWidget(self.help)
        lay.addWidget(hbox(self.install_btn, open_btn, None))
        outer.addWidget(g)

        g = QGroupBox("Virus scanner")
        lay = QVBoxLayout(g)
        self.av_state, av_help = text(), text(True)
        av_help.setText("Every file is scanned before it can enter the library. A file that is not scanned clean is "
                        "never added.")
        lay.addWidget(self.av_state)
        lay.addWidget(av_help)
        self.av_copy = QPushButton("Copy command")
        self.av_copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(engine_info().fix))
        how = QLabel("Then open the Terminal app, paste it with ⌘V and press Return. It takes a few minutes.")
        how.setObjectName("muted")
        self.av_fix = hbox(self.av_copy, how, None)
        lay.addWidget(self.av_fix)
        outer.addWidget(g)

    def install_plugin(self):
        try:
            self.svc.bridge.install_plugin()
        except Exception as e:
            QMessageBox.critical(self, "Install failed", str(e))
            return
        QMessageBox.information(self, "Plugin installed", "One more step: in Nicotine+, open Preferences → Plugins and "
                                "tick “CrateDigger Bridge”.\n\nIf it was ticked already, untick it and tick it again so "
                                "that the new version starts.")
        self.refresh()

    def refresh(self):
        color, msg = bridge_summary(self.svc)
        self.state.setText(f"<span style='color:{color}'>●</span> {msg}")
        color, msg = av_summary()
        self.av_state.setText(f"<span style='color:{color}'>●</span> {msg}")
        self.av_fix.setVisible(color != theme.OK and bool(engine_info().fix))
        st = self.svc.bridge.status()
        outdated = st.installed and self.svc.bridge.plugin_outdated()
        self.install_btn.setText("Update plugin" if outdated else "Reinstall plugin" if st.installed else "Install plugin")
        self.install_btn.setObjectName("primary" if outdated or not st.installed else "")
        self.install_btn.style().polish(self.install_btn)
        self.help.setText(
            "1. Click <b>Install plugin</b>.  2. In Nicotine+, open Preferences → Plugins and tick <b>CrateDigger "
            "Bridge</b>.  3. Make sure Nicotine+ is logged in. CrateDigger never asks for your Soulseek password."
            if not st.installed else
            "This version of CrateDigger comes with a newer plugin: click <b>Update plugin</b>, then untick and tick "
            "<b>CrateDigger Bridge</b> in Nicotine+ under Preferences → Plugins." if outdated else
            "Start Nicotine+ and check that <b>CrateDigger Bridge</b> is ticked under Preferences → Plugins. Searches "
            "wait and start by themselves once it is running." if not st.plugin_running else
            f"Searches are spaced {self.svc.settings.search_interval_s:g} seconds apart to respect the Soulseek network.")
