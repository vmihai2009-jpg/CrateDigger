"""The app's icons, drawn from small SVGs so that they are sharp at any size and take any colour."""
from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from . import theme

_LINE = 'fill="none" stroke="{c}" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"'
SHAPES = {
    "play": '<path d="M7 4.6v14.8a.8.8 0 0 0 1.2.7l12-7.4a.8.8 0 0 0 0-1.4l-12-7.4A.8.8 0 0 0 7 4.6z" fill="{c}"/>',
    "pause": '<rect x="6" y="4.5" width="4.2" height="15" rx="1.2" fill="{c}"/>'
             '<rect x="13.8" y="4.5" width="4.2" height="15" rx="1.2" fill="{c}"/>',
    "next": '<path d="M5 5.5v13l10-6.5z" fill="{c}"/><rect x="16.5" y="5.5" width="2.5" height="13" rx="1" fill="{c}"/>',
    "previous": '<path d="M19 5.5v13L9 12z" fill="{c}"/><rect x="5" y="5.5" width="2.5" height="13" rx="1" fill="{c}"/>',
    "wait": f'<circle cx="12" cy="12" r="8" {_LINE} stroke-dasharray="30 22"/>',
    "volume": f'<path d="M4 9.5v5h3.5L12 18.5v-13L7.5 9.5z" fill="{{c}}"/><path d="M15.5 9a4.2 4.2 0 0 1 0 6M18 6.5a8 8 0 0 1 0 11" {_LINE}/>',
    "plus": f'<path d="M12 5v14M5 12h14" {_LINE}/>',
    "downloads": f'<path d="M12 4v11m-4.5-4.5L12 15l4.5-4.5M5 19.5h14" {_LINE}/>',
    "review": f'<path d="M4 14v-2a8 8 0 0 1 16 0v2" {_LINE}/><rect x="3.5" y="13.5" width="4" height="6" rx="1.6" {_LINE}/>'
              f'<rect x="16.5" y="13.5" width="4" height="6" rx="1.6" {_LINE}/>',
    "library": f'<path d="M5 4.5v15M9.5 4.5v15M13.5 5.2l4.5 14" {_LINE}/>',
    "settings": f'<path d="M4 7h9m5 0h2M4 17h2m5 0h9" {_LINE}/><circle cx="15.5" cy="7" r="2.3" {_LINE}/>'
                f'<circle cx="8.5" cy="17" r="2.3" {_LINE}/>',
    "songs": f'<path d="M9 17.5V6l10-2v11.5" {_LINE}/><circle cx="6.7" cy="17.5" r="2.3" {_LINE}/>'
             f'<circle cx="16.7" cy="15.5" r="2.3" {_LINE}/>',
    "dot": '<circle cx="12" cy="12" r="5" fill="{c}"/>',
}


@lru_cache(maxsize=256)
def pixmap(name: str, color: str = theme.MUTED, size: int = 18, ratio: float = 2.0) -> QPixmap:
    pm = QPixmap(int(size * ratio), int(size * ratio))
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{SHAPES[name].replace("{c}", color)}</svg>'
    QSvgRenderer(QByteArray(svg.encode())).render(p, QRectF(0, 0, pm.width(), pm.height()))
    p.end()
    pm.setDevicePixelRatio(ratio)
    return pm


@lru_cache(maxsize=256)
def icon(name: str, color: str = theme.MUTED, size: int = 18) -> QIcon:
    i = QIcon(pixmap(name, color, size))
    i.addPixmap(pixmap(name, theme.FAINT, size), QIcon.Disabled)
    return i
