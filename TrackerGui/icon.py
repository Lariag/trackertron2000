"""The window's icon: a ring (a pizza with a hole in the centre) cut into one slice per item type, each as large as the
project's items of that type and in the type's colour (theme.py), its closed share (done and dropped) a slightly
darker tone right after the rest of it. Drawn from the project's report, so each project's window has its own."""
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap

from theme import TYPE_COLORS

# The types in the ring's order, clockwise from the top.
TYPES = ("spec", "feature", "bug", "debt", "problem")
# How much of its colour a closed share keeps: a slightly darker tone.
DARK = 0.88
# The hole's radius as a share of the ring's, and the margin around the ring as a share of the icon's size.
INNER = 0.45
MARGIN = 0.03
# The sizes drawn: the window's title bar and the taskbar pick the one that suits them.
SIZES = (16, 24, 32, 48, 64, 128, 256)


# The slices as (colour, weight): each type's open items, then its closed ones darker; none of no size.
def ring_slices(by_type):
    slices = []
    for type_ in TYPES:
        counts = by_type.get(type_, {})
        statuses = counts.get("by_status", {})
        closed = statuses.get("done", 0) + statuses.get("dropped", 0)
        color = QColor(TYPE_COLORS[type_])
        darker = QColor(round(color.red() * DARK), round(color.green() * DARK), round(color.blue() * DARK))
        slices += [(c, w) for c, w in ((color, counts.get("total", 0) - closed), (darker, closed)) if w > 0]
    return slices


# One size of the icon: each slice an annular sector between the hole and the outer edge, transparent elsewhere.
def ring_pixmap(slices, size):
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    outer = size / 2 * (1 - 2 * MARGIN)
    inner = outer * INNER
    center = QPointF(size / 2, size / 2)
    outer_box = QRectF(center.x() - outer, center.y() - outer, 2 * outer, 2 * outer)
    inner_box = QRectF(center.x() - inner, center.y() - inner, 2 * inner, 2 * inner)
    total = sum(weight for _, weight in slices)
    at = 90.0  # Qt's angles: degrees counter-clockwise from 3 o'clock; 90 is the top, and the ring goes clockwise
    for color, weight in slices:
        span = -360 * weight / total
        path = QPainterPath()
        path.arcMoveTo(outer_box, at)
        path.arcTo(outer_box, at, span)
        path.arcTo(inner_box, at + span, -span)
        path.closeSubpath()
        painter.setBrush(color)
        painter.drawPath(path)
        at += span
    painter.end()
    return pixmap


# The icon of a project from its report's items by type; None when it has no items (the window keeps its default).
def project_icon(by_type):
    slices = ring_slices(by_type)
    if not slices:
        return None
    icon = QIcon()
    for size in SIZES:
        icon.addPixmap(ring_pixmap(slices, size))
    return icon
