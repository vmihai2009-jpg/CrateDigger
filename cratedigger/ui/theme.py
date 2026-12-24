"""Colours, type and the style sheet.

Lime means one thing: the main action, and what is selected or playing. States have their own softer colours, and always
come with a word.
"""
from pathlib import Path

ACCENT = "#C4F042"
ACCENT_HOVER = "#D4FF57"
ACCENT_DIM = "#7F9A34"
ACCENT_BG = "#222A14"       # behind something selected
ON_ACCENT = "#12160A"
BG = "#0F1013"
BG2 = "#17191E"             # sidebar, cards, player
BG3 = "#22252C"             # controls
BG4 = "#2C3039"             # controls under the pointer
LINE = "#262A32"
TEXT = "#F1F3F6"
MUTED = "#9BA3B0"
FAINT = "#5D6573"
OK = "#58D0A0"
WARN = "#F7BE4F"
BAD = "#FF7B6B"
INFO = "#6DB9FF"
READY = "#B8A4FF"

_IMG = (Path(__file__).resolve().parent.parent / "resources").as_posix()

QSS = f"""
* {{ font-family: ".AppleSystemUIFont", "Inter", "Helvetica Neue"; font-size: 13px; color: {TEXT}; }}
QMainWindow, QDialog, QMessageBox, QStackedWidget > QWidget, QWidget#central {{ background: {BG}; }}
QLabel, QCheckBox, QWidget#row {{ background: transparent; }}
QLabel#h1 {{ font-size: 24px; font-weight: 700; }}
QLabel#h2 {{ font-size: 16px; font-weight: 600; }}
QLabel#muted {{ color: {MUTED}; }}
QLabel#small {{ color: {MUTED}; font-size: 11px; }}
QLabel#section {{ color: {MUTED}; font-size: 11px; font-weight: 600; }}
QWidget#card {{ background: {BG2}; border: 1px solid {LINE}; border-radius: 10px; }}
QWidget#side {{ background: {BG2}; border-right: 1px solid {LINE}; }}
QWidget#player {{ background: {BG2}; border-top: 1px solid {LINE}; }}

QListWidget#nav {{ background: transparent; border: none; outline: 0; }}
QListWidget#nav::item {{ padding: 0 10px; margin: 1px 8px; height: 32px; color: {MUTED}; border-radius: 7px; }}
QListWidget#nav::item:hover {{ color: {TEXT}; background: {BG3}; }}
QListWidget#nav::item:selected {{ color: {TEXT}; background: {BG3}; font-weight: 600; }}

QTableView {{ background: {BG}; border: none; outline: 0; gridline-color: transparent;
             selection-background-color: {ACCENT_BG}; selection-color: {TEXT}; }}
QTableView::item {{ padding: 0 8px; border-bottom: 1px solid #1A1C21; }}
QTableView::item:selected {{ background: {ACCENT_BG}; }}
QHeaderView {{ background: {BG}; }}
QHeaderView::section {{ background: {BG}; color: {MUTED}; border: none; border-bottom: 1px solid {LINE};
                       padding: 7px 12px; font-size: 11px; font-weight: 600; }}
QHeaderView::section:hover {{ color: {TEXT}; }}
QTableCornerButton::section {{ background: {BG}; border: none; }}

QPushButton {{ background: {BG3}; border: 1px solid transparent; border-radius: 8px; padding: 7px 14px; font-weight: 500; }}
QPushButton:hover {{ background: {BG4}; }}
QPushButton:pressed {{ background: {LINE}; }}
QPushButton:focus {{ border-color: {ACCENT_DIM}; }}
QPushButton:disabled {{ color: {FAINT}; background: {BG2}; }}
QPushButton::menu-indicator {{ width: 0; }}
QPushButton#primary {{ background: {ACCENT}; color: {ON_ACCENT}; font-weight: 650; padding: 8px 18px; }}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#primary:focus {{ border-color: {TEXT}; }}
QPushButton#primary:disabled {{ background: {BG3}; color: {MUTED}; }}
QPushButton#ghost {{ background: transparent; color: {MUTED}; padding: 6px 9px; }}
QPushButton#ghost:hover {{ background: {BG3}; color: {TEXT}; }}
QPushButton#ghost:checked {{ color: {TEXT}; background: {BG3}; }}
QPushButton#tab {{ background: transparent; color: {MUTED}; padding: 6px 12px; }}
QPushButton#tab:hover {{ color: {TEXT}; }}
QPushButton#tab:checked {{ background: {BG3}; color: {TEXT}; font-weight: 600; }}
QPushButton#step {{ background: {BG2}; border: 1px solid {LINE}; border-radius: 10px; padding: 0; text-align: left; }}
QPushButton#step:hover {{ background: {BG3}; }}
QPushButton#step:focus {{ border-color: {ACCENT_DIM}; }}
QPushButton#step:disabled {{ background: {BG2}; }}
QPushButton#step[look="next"] {{ border-color: {ACCENT}; }}
QPushButton#step[look="you"] {{ border-color: {WARN}; }}
QPushButton#round {{ background: {TEXT}; border-radius: 18px; padding: 0; }}
QPushButton#round:hover {{ background: white; }}
QPushButton#round:disabled {{ background: {BG3}; }}

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit, QTextBrowser, QTableWidget {{
    background: {BG2}; border: 1px solid {LINE}; border-radius: 8px; padding: 6px 9px;
    selection-background-color: {ACCENT_DIM}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus {{ border-color: {ACCENT_DIM}; }}
QTableView QLineEdit {{ border-radius: 0; padding: 0 6px; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{ image: url("{_IMG}/down.svg"); width: 14px; height: 14px; }}
QComboBox QAbstractItemView {{ background: {BG2}; border: 1px solid {LINE}; selection-background-color: {BG4}; outline: 0; }}
QProgressBar {{ background: {BG3}; border: none; border-radius: 3px; max-height: 6px; color: transparent; }}
QProgressBar::chunk {{ background: {INFO}; border-radius: 3px; }}
QSlider::groove:horizontal {{ background: {BG4}; height: 4px; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {MUTED}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {TEXT}; width: 12px; margin: -4px 0; border-radius: 6px; }}
QSplitter::handle {{ background: transparent; width: 14px; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background: {BG4}; border-radius: 3px; min-height: 30px; min-width: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background: none; width: 0; height: 0; }}
QToolTip {{ background: {BG4}; color: {TEXT}; border: 1px solid {LINE}; padding: 6px; }}
QCheckBox {{ spacing: 8px; }}
QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid {FAINT}; background: {BG2}; border-radius: 4px; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; image: url("{_IMG}/check.svg"); }}
QCheckBox::indicator:disabled {{ border-color: {LINE}; }}
QGroupBox {{ background: {BG2}; border: 1px solid {LINE}; border-radius: 10px; margin-top: 30px; padding: 12px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 2px; top: 6px; color: {TEXT}; font-weight: 600; }}
QMenu {{ background: {BG2}; border: 1px solid {LINE}; border-radius: 8px; padding: 5px; }}
QMenu::item {{ padding: 6px 22px 6px 12px; border-radius: 5px; }}
QMenu::item:selected {{ background: {BG4}; }}
QMenu::item:disabled {{ color: {FAINT}; }}
QMenu::separator {{ height: 1px; background: {LINE}; margin: 5px 8px; }}
"""
