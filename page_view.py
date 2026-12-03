"""
Graphics view with annotation overlays for PAGE XML segmentation editing.

Provides:
  - QGraphicsView with scroll-wheel zoom and keyboard panning
  - AnnotationItem / RegionItem: selectable path items for text-line coords,
    baselines, and region outlines
  - VertexHandle: draggable round handles for editing polygon vertices
  - Line-number labels drawn at the top-left of each coords polygon
  - Two-phase line drawing (coords → baseline)
  - Text-mode click-to-select-nearest-line
"""

from PyQt6.QtCore import Qt, QPoint, pyqtSignal
from PyQt6.QtGui import QPixmap, QColor, QPen, QBrush, QPainterPath, QPainterPathStroker, QPainter
from PyQt6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QGraphicsPathItem,
    QGraphicsItem, QGraphicsEllipseItem, QGraphicsSimpleTextItem,
    QStyle, QStyleOptionGraphicsItem,
)

# ---------------------------------------------------------------------------
# Visual style constants
# ---------------------------------------------------------------------------

# Outline thickness and handle size are in scene (image) units, so they scale
# with the canvas as the user zooms in and out.
LINE_WIDTH = 2.0

COORDS_COLOR = QColor(255, 255, 0)
BASELINE_COLOR = QColor(0, 255, 255)
REGION_COLOR = QColor(255, 100, 100, 180)
SELECTED_COLOR = QColor("red")
SELECTED_BASELINE_COLOR = QColor("lime")     # selected baseline highlight colour
HIGHLIGHT_COLOR = QColor(0, 120, 255)
BRUSH_REGION = QBrush(QColor(255, 100, 100, 30))
BRUSH_SELECTED = QBrush(QColor(255, 0, 0, 40))
BRUSH_HIGHLIGHT = QBrush(QColor(0, 120, 255, 60))     # text-mode line highlight
HANDLE_BRUSH = QBrush(QColor("white"))
HANDLE_PEN = QPen(QColor("red"), 2)
HANDLE_SIZE = 8          # default vertex-handle size, in scene units


def make_line_pen(color, width, style=Qt.PenStyle.SolidLine):
    """Return a pen whose width is in scene units, so it scales with the zoom."""
    pen = QPen(color, width)
    pen.setStyle(style)
    return pen


def annotation_pen(points_attr, selected, width):
    """Outline pen for a coords/baseline item."""
    if points_attr == "baseline":
        color = SELECTED_BASELINE_COLOR if selected else BASELINE_COLOR
    else:
        color = SELECTED_COLOR if selected else COORDS_COLOR
    return make_line_pen(color, width)


def region_pen(selected, width):
    """Outline pen for a region item."""
    return make_line_pen(SELECTED_COLOR if selected else REGION_COLOR, width)


# ---------------------------------------------------------------------------
# Coordinate → QPainterPath helper
# ---------------------------------------------------------------------------

def points_to_path(pts):
    """Convert a list of (x, y) tuples to an open QPainterPath."""
    if not pts:
        return QPainterPath()
    path = QPainterPath()
    path.moveTo(*pts[0])
    for p in pts[1:]:
        path.lineTo(*p)
    return path

# ---------------------------------------------------------------------------
# Line-number label (white text with black outline)
# ---------------------------------------------------------------------------

class OutlinedLabelItem(QGraphicsSimpleTextItem):
    """White text with a black outline so it stays visible on any background."""

    def __init__(self, text):
        super().__init__(text)
        self.white_pen = QPen(QColor("white"), 1.1)
        self.black_pen = QPen(QColor("black"), 3.0)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        path = QPainterPath()
        path.addText(0, 0, self.font(), self.text())
        painter.save()
        painter.setPen(self.black_pen)
        painter.drawPath(path)
        painter.setPen(self.white_pen)
        painter.drawPath(path)
        painter.restore()

# ---------------------------------------------------------------------------
# Vertex handle (draggable white circle)
# ---------------------------------------------------------------------------

class VertexHandle(QGraphicsEllipseItem):
    """
    A draggable circular handle for editing a polygon/polyline vertex.

    *points_list* — reference to the model list (e.g. line.coords) so edits
                    write through immediately.
    *idx*         — index into points_list that this handle controls.
    *path_item*   — the AnnotationItem/RegionItem whose path is re-built on drag.
    *on_release*  — callback fired when the mouse button is released.
    *closed*      — if True, first and last points are kept in sync
                    (for closed polygons — coords/regions, not baselines).
    *size*        — diameter in scene units (scales with the canvas zoom).
    """
    def __init__(self, points_list, idx, path_item, on_release=None, closed=False,
                 size=HANDLE_SIZE):
        # Centred rectangle of size × size, in scene units
        half = size / 2.0
        super().__init__(-half, -half, size, size)
        self.points_list = points_list
        self.idx = idx
        self.path_item = path_item
        self.on_release = on_release
        self.closed = closed

        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges, True)
        self.setBrush(HANDLE_BRUSH)
        self.setPen(HANDLE_PEN)
        self.setZValue(10)
        if idx < len(points_list):
            self.setPos(*points_list[idx])

    def _sync_closed_polygon(self):
        """
        For closed polygons, make sure points_list[0] == points_list[-1].
        When the first vertex moves, push the change to the last and vice versa.
        """
        if not self.closed or len(self.points_list) < 3:
            return
        if self.idx == 0:
            self.points_list[-1] = self.points_list[0]
        elif self.idx == len(self.points_list) - 1:
            self.points_list[0] = self.points_list[-1]

    def itemChange(self, change, value):
        """
        Intercept ItemPositionChange to update the model and the parent path
        in real-time during a drag.
        """
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange and self.scene():
            new_pos = value
            if self.idx < len(self.points_list):
                self.points_list[self.idx] = (new_pos.x(), new_pos.y())
                self._sync_closed_polygon()
                if self.path_item:
                    new_path = points_to_path(self.points_list)
                    self.path_item.setPath(new_path)
        return super().itemChange(change, value)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        pos = self.pos()
        if self.idx < len(self.points_list):
            self.points_list[self.idx] = (pos.x(), pos.y())
            self._sync_closed_polygon()
        if self.on_release:
            self.on_release()


# ---------------------------------------------------------------------------
# Annotation item  (line coords / baseline)
# ---------------------------------------------------------------------------

class AnnotationItem(QGraphicsPathItem):
    """
    A selectable path item for a text-line coordinate polygon or baseline.

    *points_attr* is "coords" or "baseline" — used to look up the right
    attribute on *data_obj* (a PageTextLine).
    `shape()` returns an 8 px wide stroke so that clicks near the outline
    register as hits (polygons only respond to border clicks).
    """
    def __init__(self, path, data_obj, points_attr, line_width=LINE_WIDTH,
                 parent=None):
        super().__init__(path, parent)
        self.data_obj = data_obj
        self.points_attr = points_attr
        self._line_width = line_width
        self._normal_pen = annotation_pen(points_attr, False, line_width)
        self.setPen(self._normal_pen)
        self.setAcceptHoverEvents(True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)

    def points_list(self):
        """Return the model list this item controls."""
        return getattr(self.data_obj, self.points_attr)

    def set_line_width(self, width):
        """Change the outline thickness (in scene units)."""
        self._line_width = width
        self._normal_pen = annotation_pen(self.points_attr, False, width)
        self.setPen(annotation_pen(self.points_attr, self.isSelected(), width))

    def shape(self):
        """
        Override default shape to produce a wide outline (8 px) so the item
        is only picked up on its border, not its interior.
        """
        p = QPainterPath(self.path())
        if self.points_attr == "coords" and len(self.points_list()) >= 3:
            p.closeSubpath()
        stroker = QPainterPathStroker()
        stroker.setWidth(8)
        return stroker.createStroke(p)

    def paint(self, painter, option, widget=None):
        """Draw only our selection pen, not Qt's dashed selection rectangle."""
        option = QStyleOptionGraphicsItem(option)
        option.state = option.state & ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)

    def itemChange(self, change, value):
        """Swap pen between normal and selected colour."""
        if change == QGraphicsItem.GraphicsItemChange.ItemSelectedChange:
            self.setPen(annotation_pen(self.points_attr, bool(value),
                                      self._line_width))
        return super().itemChange(change, value)


# ---------------------------------------------------------------------------
# Region item
# ---------------------------------------------------------------------------

class RegionItem(QGraphicsPathItem):
    """
    A selectable path item for a text-region outline.
    Has a semi-transparent fill and responds to border clicks via shape().
    """
    def __init__(self, path, region, line_width=LINE_WIDTH, parent=None):
        super().__init__(path, parent)
        self.region = region
        self._line_width = line_width
        self._normal_pen = region_pen(False, line_width)
        self.setPen(self._normal_pen)
        self.setBrush(BRUSH_REGION)
        self.setAcceptHoverEvents(True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)

    def shape(self):
        stroker = QPainterPathStroker()
        stroker.setWidth(8)
        return stroker.createStroke(self.path())

    def points_list(self):
        return self.region.coords

    def set_line_width(self, width):
        """Change the outline thickness (in scene units)."""
        self._line_width = width
        self._normal_pen = region_pen(False, width)
        self.setPen(region_pen(self.isSelected(), width))

    def paint(self, painter, option, widget=None):
        """Draw only our selection pen, not Qt's dashed selection rectangle."""
        option = QStyleOptionGraphicsItem(option)
        option.state = option.state & ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemSelectedChange:
            self.setPen(region_pen(bool(value), self._line_width))
            self.setBrush(BRUSH_SELECTED if value else BRUSH_REGION)
        return super().itemChange(change, value)


# ---------------------------------------------------------------------------
# Main graphics view
# ---------------------------------------------------------------------------

class PageView(QGraphicsView):
    """
    The central image viewer and annotation editor.

    Signals
    -------
    selection_changed(data_obj)  — emitted when the user clicks an item
    handle_released(data_obj)    — emitted after a vertex drag or delete
    line_drawn(coords, baseline) — emitted when the two-phase drawing finishes
    region_drawn(coords)         — emitted when a new region polygon is finished
    cut_drawn(cut_points)        — emitted when a split cut line is finished
    """

    selection_changed = pyqtSignal(object)
    handle_released = pyqtSignal(object)
    line_drawn = pyqtSignal(object, object)  # coords, baseline
    region_drawn = pyqtSignal(object)        # coords
    cut_drawn = pyqtSignal(object)           # open cut polyline points
    drawing_cancelled = pyqtSignal()         # drawing aborted (Escape / empty)
    clean_requested = pyqtSignal(object)     # data_obj whose points to clean
    new_line_requested = pyqtSignal()
    new_region_requested = pyqtSignal()
    status_message = pyqtSignal(str, int)    # message, timeout_ms
    move_line_requested = pyqtSignal(object, str)  # line, direction ("up"/"down")
    view_resized = pyqtSignal()              # emitted after a resize repaint

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)

        self._pixmap_item = None
        self._annotation_items = []   # all RegionItem / AnnotationItem objects
        self._vertex_handles = []
        self._line_labels = []        # QGraphicsTextItem for line numbers
        self._text_highlight_item = None
        self._all_lines = []          # flattened list of all PageTextLines
        self._press_pos = None        # for text-mode click-detection
        self._pending_click = None    # [scene_pos, press_vp, last_vp, moved] click vs drag
        self._delete_gesture = None   # "alt" / "right" while sweeping vertices to delete
        self._delete_last_vp = None   # last view position of a delete sweep
        self._selected_attr = None    # "coords", "baseline", or "region" — tracks last-clicked attr type
        self._selected_obj = None     # currently selected data_obj (region or line), or None
        self.edit_mode = "segmentation"
        self.handle_size = HANDLE_SIZE  # size of vertex handles / draw dots (scene units)
        self.line_width = LINE_WIDTH    # outline thickness (scene units)

        # Two-phase line drawing state (segmentation mode only)
        self._drawing_line = False
        self._drawing_region = False
        self._drawing_cut = False
        self._draw_phase = None       # "coords", "baseline", or "cut"
        self._draw_coords = []
        self._draw_baseline = []
        self._draw_coords_item = None
        self._draw_baseline_item = None
        self._draw_handles = []

        # Zoom / pan settings
        self.scroll_wheel_zoom_factor = 1.03
        self.keyboard_zoom_factor = 1.25
        self.keyboard_span_factor = 50

        self.setTransformationAnchor(
            QGraphicsView.ViewportAnchor.AnchorUnderMouse
        )
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    # -----------------------------------------------------------------------
    # Image / annotation loading
    # -----------------------------------------------------------------------

    def load_image(self, image_path):
        """Clear the scene and load a new background image."""
        self.cancel_drawing()
        self._scene.clear()
        self._annotation_items = []
        self._vertex_handles = []
        self._line_labels = []
        self._text_highlight_item = None
        self._selected_obj = None
        pixmap = QPixmap(image_path)
        if pixmap.isNull():
            raise RuntimeError(f"Could not load image: {image_path}")
        self._pixmap_item = QGraphicsPixmapItem(pixmap)
        self._scene.addItem(self._pixmap_item)

    def _make_label(self, text, x, y, labels_list):
        """Create a small white label with a black outline at (x, y) that ignores view transforms."""
        lbl = OutlinedLabelItem(text)
        lbl.setZValue(15)
        lbl.setPos(x, y)
        lbl.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations, True)
        # Labels are display-only: never let them swallow clicks meant for the
        # line / vertex handle underneath them.
        lbl.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self._scene.addItem(lbl)
        labels_list.append(lbl)

    def load_annotations(self, doc):
        """
        Create RegionItem / AnnotationItem / VertexHandle / labels from
        the PageDocument model.
        """
        self._all_lines = doc.all_lines
        for region in doc.regions:
            # Region outline (only in segmentation mode)
            if self.edit_mode == "segmentation" and len(region.coords) >= 3:
                rpath = points_to_path(region.coords)
                ritem = RegionItem(rpath, region, self.line_width)
                self._scene.addItem(ritem)
                self._annotation_items.append(ritem)

            # Line items + line-number labels
            for i, line in enumerate(region.lines, 1):
                if self.edit_mode == "segmentation":
                    if len(line.coords) >= 2:
                        lpath = points_to_path(line.coords)
                        litem = AnnotationItem(lpath, line, "coords",
                                               self.line_width)
                        self._scene.addItem(litem)
                        self._annotation_items.append(litem)
                        # Place a number label at the top-left of the coords bbox
                        xs = [p[0] for p in line.coords]
                        ys = [p[1] for p in line.coords]
                        self._make_label(str(i), min(xs), (max(ys) + min(ys)) / 2, self._line_labels)

                    if len(line.baseline) >= 2:
                        bpath = points_to_path(line.baseline)
                        bitem = AnnotationItem(bpath, line, "baseline",
                                               self.line_width)
                        self._scene.addItem(bitem)
                        self._annotation_items.append(bitem)

    def _clear_labels(self, labels_list):
        """Remove all labels in *labels_list* from the scene."""
        for lbl in labels_list:
            self._scene.removeItem(lbl)
        labels_list.clear()

    def refresh_annotations(self, doc):
        """Full rebuild: remove everything and re-run load_annotations."""
        self.cancel_drawing()
        self._remove_handles()
        self.clear_line_highlight()
        self._clear_labels(self._line_labels)
        to_remove = [it for it in self._annotation_items]
        for it in to_remove:
            self._scene.removeItem(it)
        self._annotation_items = []
        self._selected_obj = None
        self.load_annotations(doc)

    # -----------------------------------------------------------------------
    # Line highlight (text mode)
    # -----------------------------------------------------------------------

    def show_line_highlight(self, line):
        """Draw a semi-transparent blue polygon over *line* (text-mode selection)."""
        self.clear_line_highlight()
        if not line.coords or len(line.coords) < 2:
            return
        path = points_to_path(line.coords)
        if len(line.coords) >= 3:
            path.closeSubpath()
        item = QGraphicsPathItem(path)
        item.setPen(make_line_pen(HIGHLIGHT_COLOR, self.line_width))
        item.setBrush(BRUSH_HIGHLIGHT)
        item.setZValue(5)
        self._scene.addItem(item)
        self._text_highlight_item = item

    def clear_line_highlight(self):
        if self._text_highlight_item:
            self._scene.removeItem(self._text_highlight_item)
            self._text_highlight_item = None

    def center_on_line(self, line):
        """
        Vertically centre the line's coords polygon in the viewport,
        clamped to the available scroll range (i.e. top/bottom lines land
        where they can, not necessarily dead-centre).
        """
        if not line.coords or len(line.coords) < 2:
            return
        xs = [p[0] for p in line.coords]
        ys = [p[1] for p in line.coords]
        cx = (min(xs) + max(xs)) / 2
        cy = (min(ys) + max(ys)) / 2
        hbar = self.horizontalScrollBar()
        h_value = hbar.value()
        self.centerOn(cx, cy)
        hbar.setValue(h_value)

    # -----------------------------------------------------------------------
    # Hit testing
    # -----------------------------------------------------------------------

    def _find_nearest_line(self, scene_pos):
        """
        Return the line whose coords centroid is closest to *scene_pos*.
        Used in text mode for click-to-select.
        """
        best_dist = float("inf")
        best_line = None
        x, y = scene_pos.x(), scene_pos.y()
        for line in self._all_lines:
            if not line.coords:
                continue
            cx = sum(p[0] for p in line.coords) / len(line.coords)
            cy = sum(p[1] for p in line.coords) / len(line.coords)
            dx = x - cx
            dy = y - cy
            dist = dx * dx + dy * dy
            if dist < best_dist:
                best_dist = dist
                best_line = line
        return best_line

    # -----------------------------------------------------------------------
    # Vertex handles
    # -----------------------------------------------------------------------

    def _make_handle(self, pts, idx, path_item):
        """Create a VertexHandle and add it to the scene."""
        # Closed-polygon detection: regions and coords are closed; baselines are open
        closed = hasattr(path_item, 'region') or getattr(path_item, 'points_attr', None) == "coords"
        handle = VertexHandle(pts, idx, path_item,
                              on_release=self._on_handle_release,
                              closed=closed,
                              size=self.handle_size)
        self._scene.addItem(handle)
        self._vertex_handles.append(handle)

    def set_handle_size(self, size):
        """Set the size of vertex handles / drawing dots (in scene units)."""
        size = max(2, int(size))
        if size == self.handle_size:
            return
        self.handle_size = size
        # Refresh handles that are currently visible so the change applies at once
        if self._vertex_handles:
            self._show_handles(self._vertex_handles[0].path_item)

    def set_line_width(self, width):
        """Set the outline thickness (in scene units) for all items."""
        width = max(0.5, float(width))
        if width == self.line_width:
            return
        self.line_width = width
        # Update items already in the scene so the change applies at once
        for item in self._annotation_items:
            item.set_line_width(width)
        if self._text_highlight_item is not None:
            self._text_highlight_item.setPen(
                make_line_pen(HIGHLIGHT_COLOR, width)
            )

    def _show_handles(self, annotation_item):
        """Remove old handles and create new ones for all vertices of *annotation_item*."""
        self._remove_handles()
        pts = annotation_item.points_list()
        for i in range(len(pts)):
            self._make_handle(pts, i, annotation_item)

    def _remove_handles(self):
        for h in self._vertex_handles:
            self._scene.removeItem(h)
        self._vertex_handles = []

    def _on_handle_release(self):
        """Emit handle_released for the item that owns the first handle."""
        data_obj = None
        if self._vertex_handles:
            h = self._vertex_handles[0]
            if hasattr(h.path_item, 'region'):
                data_obj = h.path_item.region
            elif hasattr(h.path_item, 'data_obj'):
                data_obj = h.path_item.data_obj
        if data_obj:
            self.handle_released.emit(data_obj)

    # -----------------------------------------------------------------------
    # Two-phase line drawing
    # -----------------------------------------------------------------------

    def start_drawing_line(self):
        """Enter drawing mode: first phase collects coords, second phase baseline."""
        self._drawing_line = True
        self._drawing_region = False
        self._drawing_cut = False
        self._draw_phase = "coords"
        self._draw_coords = []
        self._draw_baseline = []
        self._remove_handles()
        self._clean_draw_items()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.status_message.emit("Adding new line: click to draw region, right-click or press the Enter key to close polygon.", 0)

    def start_drawing_region(self):
        """Enter drawing mode for a new region: collect the polygon coords only."""
        self._drawing_line = True
        self._drawing_region = True
        self._drawing_cut = False
        self._draw_phase = "coords"
        self._draw_coords = []
        self._draw_baseline = []
        self._remove_handles()
        self._clean_draw_items()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.status_message.emit("Adding new region: click to draw region, right-click or press the Enter key to close polygon.", 0)

    def start_drawing_cut(self):
        """Enter drawing mode for a split cut line (an open polyline)."""
        self._drawing_line = True
        self._drawing_region = False
        self._drawing_cut = True
        self._draw_phase = "cut"
        self._draw_coords = []
        self._draw_baseline = []
        self._remove_handles()
        self._clean_draw_items()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.status_message.emit(
            "Drawing cut line: click to add points, right-click or press Enter to apply, Escape to cancel.",
            0,
        )

    def cancel_drawing(self):
        """Abort drawing and reset state."""
        was_drawing = self._drawing_line
        self._drawing_line = False
        self._drawing_region = False
        self._drawing_cut = False
        self._draw_phase = None
        self._draw_coords = []
        self._draw_baseline = []
        self._clean_draw_items()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.status_message.emit("", 0)
        if was_drawing:
            self.drawing_cancelled.emit()

    def _clean_draw_items(self):
        """Remove temporary preview items for the current drawing phase."""
        if self._draw_coords_item:
            self._scene.removeItem(self._draw_coords_item)
            self._draw_coords_item = None
        if self._draw_baseline_item:
            self._scene.removeItem(self._draw_baseline_item)
            self._draw_baseline_item = None
        for h in self._draw_handles:
            self._scene.removeItem(h)
        self._draw_handles = []

    def _make_draw_dot(self, pt, brush, z):
        size = self.handle_size
        half = size / 2.0
        h = QGraphicsEllipseItem(-half, -half, size, size)
        h.setPos(*pt)
        h.setBrush(brush)
        h.setPen(QPen(QColor("red"), 2))
        h.setZValue(z)
        self._scene.addItem(h)
        self._draw_handles.append(h)

    def _update_draw_display(self):
        """Redraw the temporary polygon/polyline and vertex dots during drawing."""
        self._clean_draw_items()
        if self._draw_coords:
            path = points_to_path(self._draw_coords)
            if self._draw_phase == "baseline" and len(self._draw_coords) >= 3:
                path.closeSubpath()
            item = QGraphicsPathItem(path)
            if self._drawing_cut:
                pen = make_line_pen(QColor("magenta"), self.line_width)
                pen.setStyle(Qt.PenStyle.DashDotLine)
            else:
                pen = make_line_pen(QColor("lime"), self.line_width)
                if self._draw_phase == "coords":
                    pen.setStyle(Qt.PenStyle.DashLine)
            item.setPen(pen)
            item.setZValue(20)
            self._scene.addItem(item)
            self._draw_coords_item = item
            for pt in self._draw_coords:
                self._make_draw_dot(pt, QBrush(QColor("white")), 21)
        if self._draw_baseline:
            if len(self._draw_baseline) >= 2:
                path = points_to_path(self._draw_baseline)
                item = QGraphicsPathItem(path)
                item.setPen(make_line_pen(QColor("cyan"), self.line_width))
                item.setZValue(22)
                self._scene.addItem(item)
                self._draw_baseline_item = item
            for pt in self._draw_baseline:
                self._make_draw_dot(pt, QBrush(QColor("cyan")), 23)

    def _confirm_draw_coords(self):
        """Close the polygon (first point = last point) and finish the coords phase."""
        if self._drawing_cut:
            self._finish_draw_cut()
            return
        if self._draw_coords and self._draw_coords[0] != self._draw_coords[-1]:
            self._draw_coords.append(self._draw_coords[0])
        if self._drawing_region:
            self._finish_draw_region()
        else:
            self._finish_draw_coords()

    def _finish_draw_cut(self):
        """Finish drawing: emit cut_drawn with the open cut polyline points."""
        if len(self._draw_coords) < 2:
            self.cancel_drawing()
            return
        self._drawing_line = False
        self._drawing_cut = False
        self._draw_phase = None
        self._clean_draw_items()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        points = list(self._draw_coords)
        self._draw_coords = []
        self._draw_baseline = []
        self.cut_drawn.emit(points)

    def _finish_draw_region(self):
        """Finish drawing a region: emit region_drawn signal with its coords."""
        if len(self._draw_coords) < 3:
            self.cancel_drawing()
            return
        self._drawing_line = False
        self._drawing_region = False
        self._draw_phase = None
        self._clean_draw_items()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        coords = list(self._draw_coords)
        self._draw_coords = []
        self._draw_baseline = []
        self.region_drawn.emit(coords)

    def _finish_draw_coords(self):
        """Close the coords phase and switch to baseline phase."""
        if len(self._draw_coords) < 3:
            self.cancel_drawing()
            return
        self._draw_phase = "baseline"
        self._update_draw_display()
        self.status_message.emit("Draw the two baseline points.", 0)

    def _finish_draw_baseline(self):
        """Finish drawing: emit line_drawn signal with (coords, baseline)."""
        if len(self._draw_baseline) < 2:
            self.cancel_drawing()
            return
        self._drawing_line = False
        self._draw_phase = None
        self._clean_draw_items()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        coords = list(self._draw_coords)
        baseline = list(self._draw_baseline)
        self._draw_coords = []
        self._draw_baseline = []
        self.line_drawn.emit(coords, baseline)

    # -----------------------------------------------------------------------
    # Zoom / pan events
    # -----------------------------------------------------------------------

    def reset_zoom(self):
        self.resetTransform()
        if self._pixmap_item:
            self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)

    def _zoom_to_fit_width(self):
        """Zoom so the image's width fills the viewport width, then scroll to the top."""
        self._fit_to_width()
        self.verticalScrollBar().setValue(self.verticalScrollBar().minimum())
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().minimum())

    def _fit_to_width(self):
        """Zoom so the image's width fills the current viewport width (preserving aspect)."""
        if not self._pixmap_item:
            return
        view_w = self.viewport().width()
        img_w = self._pixmap_item.pixmap().width()
        if not view_w or not img_w:
            return
        scale = view_w / img_w
        self.resetTransform()
        self.scale(scale, scale)

    def resizeEvent(self, event):
        self.reset_zoom()
        self.view_resized.emit()

    def wheelEvent(self, event):
        factor = self.scroll_wheel_zoom_factor
        if event.angleDelta().y() < 0:
            factor = 1 / factor
        self.scale(factor, factor)

    def keyPressEvent(self, event):
        key = event.key()
        # Drawing-mode keyboard shortcuts
        if self._drawing_line:
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self._draw_phase == "coords":
                    self._confirm_draw_coords()
                elif self._draw_phase == "baseline":
                    self._finish_draw_baseline()
                elif self._draw_phase == "cut":
                    self._finish_draw_cut()
            elif key == Qt.Key.Key_Escape:
                self.cancel_drawing()
            elif key == Qt.Key.Key_Backspace:
                if self._draw_phase in ("coords", "cut") and self._draw_coords:
                    self._draw_coords.pop()
                    self._update_draw_display()
                elif self._draw_phase == "baseline" and self._draw_baseline:
                    self._draw_baseline.pop()
                    self._update_draw_display()
            return
        # Navigation
        if key in (Qt.Key.Key_Plus, Qt.Key.Key_Minus):
            factor = self.keyboard_zoom_factor
            if key == Qt.Key.Key_Minus:
                factor = 1 / factor
            self.scale(factor, factor)
        elif key == Qt.Key.Key_0:
            self.reset_zoom()
        elif key == Qt.Key.Key_Left:
            self.horizontalScrollBar().setValue(
                self.horizontalScrollBar().value() - self.keyboard_span_factor
            )
        elif key == Qt.Key.Key_Right:
            self.horizontalScrollBar().setValue(
                self.horizontalScrollBar().value() + self.keyboard_span_factor
            )
        elif key == Qt.Key.Key_Up:
            self.verticalScrollBar().setValue(
                self.verticalScrollBar().value() - self.keyboard_span_factor
            )
        elif key == Qt.Key.Key_Down:
            self.verticalScrollBar().setValue(
                self.verticalScrollBar().value() + self.keyboard_span_factor
            )
        elif key == Qt.Key.Key_M and self.edit_mode == "segmentation":
            data_obj = self._selected_obj
            if data_obj is not None:
                self.clean_requested.emit(data_obj)
        elif key == Qt.Key.Key_N and self.edit_mode == "segmentation":
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.new_region_requested.emit()
            else:
                self.new_line_requested.emit()
        else:
            super().keyPressEvent(event)

    def _move_selected_line(self, direction):
        """
        Emit move_line_requested for the currently selected text line
        (Ctrl+Up / Ctrl+Down).
        """
        if self.edit_mode != "segmentation":
            return
        line = self._selected_obj
        if line is not None and hasattr(line, 'baseline'):
            self.move_line_requested.emit(line, direction)

    def _select_adjacent_line(self, forward):
        """
        Tab / Shift+Tab: select the next/previous line in document order.
        With no line selected (or a region selected), jump to the first/last line.
        """
        lines = self._all_lines
        if not lines:
            return
        cur = self._selected_obj
        if cur is not None and hasattr(cur, 'baseline') and cur in lines:
            idx = lines.index(cur)
            new_idx = idx + (1 if forward else -1)
            if new_idx >= len(lines):
                new_idx = 0
            target = lines[new_idx]
        else:
            target = lines[0] if forward else lines[-1]
        self._selected_obj = target
        self._selected_attr = "coords"
        self.selection_changed.emit(target)

    # -----------------------------------------------------------------------
    # Vertex find/delete helpers
    # -----------------------------------------------------------------------

    def _find_closest_segment(self, pts, scene_pos):
        """
        Return the index (1‑based) at which inserting a new vertex would
        split the closest edge.
        """
        if len(pts) < 2:
            return 0
        best_idx = 0
        best_dist = float("inf")
        x, y = scene_pos.x(), scene_pos.y()
        for i in range(len(pts) - 1):
            ax, ay = pts[i]
            bx, by = pts[i + 1]
            abx, aby = bx - ax, by - ay
            apx, apy = x - ax, y - ay
            ab_len2 = abx * abx + aby * aby
            if ab_len2 == 0:
                continue
            t = (apx * abx + apy * aby) / ab_len2
            t = max(0, min(1, t))
            cx = ax + t * abx
            cy = ay + t * aby
            dx, dy = x - cx, y - cy
            dist = dx * dx + dy * dy
            if dist < best_dist:
                best_dist = dist
                best_idx = i
        return best_idx + 1

    def _delete_vertex(self, handle):
        """
        Delete the vertex controlled by *handle* from its points list.
        Minimum 2 points are preserved.

        For closed polygons (regions and line coords) the first and last
        points are the same physical vertex — deleting either one removes
        both and makes the new first point the new last point.
        """
        pts = handle.points_list
        idx = handle.idx
        if len(pts) <= 2:
            return
        closed = handle.closed and pts[0] == pts[-1]
        if closed and idx in (0, len(pts) - 1):
            # Drop the duplicated closing point and the opening point,
            # then re-close the polygon at the new first point.
            del pts[-1]
            del pts[0]
            pts.append(pts[0])
        else:
            del pts[idx]
        data_obj = getattr(handle.path_item, 'region', None) or getattr(handle.path_item, 'data_obj', None)
        if data_obj:
            self.handle_released.emit(data_obj)

    def _delete_vertices_along(self, start_vp, end_vp):
        """Delete every vertex handle the cursor passes over between two points."""
        if start_vp is None:
            start_vp = end_vp
        dx = end_vp.x() - start_vp.x()
        dy = end_vp.y() - start_vp.y()
        # Sample every few screen pixels so a fast sweep cannot skip a vertex.
        steps = max(1, max(abs(dx), abs(dy)) // 4)
        for i in range(1, steps + 1):
            pos = QPoint(round(start_vp.x() + dx * i / steps),
                         round(start_vp.y() + dy * i / steps))
            handle = self._hit_test_handle(pos)
            if handle is not None:
                self._delete_vertex(handle)

    # -----------------------------------------------------------------------
    # Selection helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _point_segment_distance(px, py, ax, ay, bx, by):
        """Shortest distance from (px, py) to the segment (ax, ay)-(bx, by)."""
        abx, aby = bx - ax, by - ay
        apx, apy = px - ax, py - ay
        denom = abx * abx + aby * aby
        if denom == 0:
            return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
        t = max(0.0, min(1.0, (apx * abx + apy * aby) / denom))
        cx, cy = ax + t * abx, ay + t * aby
        return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5

    def _distance_to_item(self, item, scene_pos):
        """Distance (in scene units) from *scene_pos* to the item's outline."""
        pts = item.points_list()
        if len(pts) < 2:
            return float("inf")
        closed = isinstance(item, RegionItem) or getattr(item, "points_attr", None) == "coords"
        x, y = scene_pos.x(), scene_pos.y()
        best = float("inf")
        count = len(pts) if closed else len(pts) - 1
        for i in range(count):
            ax, ay = pts[i]
            bx, by = pts[(i + 1) % len(pts)]
            dist = self._point_segment_distance(x, y, ax, ay, bx, by)
            if dist < best:
                best = dist
        return best

    def _hit_tolerance(self):
        """Click tolerance around an outline, in scene units (≈6 screen px)."""
        scale = self.transform().m11() or 1.0
        return max(4.0, 6.0 / scale)

    def _hit_test_annotation(self, scene_pos):
        """
        Return the annotation/region outline nearest to *scene_pos*, or None.

        This is done independently of Qt's hit-testing so that non-interactive
        overlays (line-number labels) and imprecise touch input can never steal
        a click from the item the user meant to select.
        """
        tolerance = self._hit_tolerance()
        best_item = None
        best_dist = tolerance
        for item in reversed(self._annotation_items):
            rect = item.boundingRect().adjusted(
                -tolerance, -tolerance, tolerance, tolerance
            )
            if not rect.contains(scene_pos):
                continue
            dist = self._distance_to_item(item, scene_pos)
            if dist < best_dist:
                best_dist = dist
                best_item = item
        return best_item

    def _hit_test_handle(self, view_pos):
        """
        Return the topmost vertex handle under *view_pos*, or None.

        Uses the view's item stack so overlays (labels) above a handle cannot
        hide it.
        """
        for item in self.items(view_pos):
            if isinstance(item, VertexHandle):
                return item
        return None

    @staticmethod
    def _point_in_polygon(pts, scene_pos):
        """Ray-casting point-in-polygon test (polygon may repeat its first point)."""
        if len(pts) < 3:
            return False
        x, y = scene_pos.x(), scene_pos.y()
        inside = False
        j = len(pts) - 1
        for i in range(len(pts)):
            xi, yi = pts[i]
            xj, yj = pts[j]
            if (yi > y) != (yj > y):
                x_cross = (xj - xi) * (y - yi) / (yj - yi) + xi
                if x < x_cross:
                    inside = not inside
            j = i
        return inside

    def _hit_test_line_interior(self, scene_pos):
        """Return the topmost line-coords item whose polygon contains *scene_pos*."""
        for item in reversed(self._annotation_items):
            if isinstance(item, RegionItem):
                continue
            if getattr(item, "points_attr", None) != "coords":
                continue
            if not item.boundingRect().contains(scene_pos):
                continue
            if self._point_in_polygon(item.points_list(), scene_pos):
                return item
        return None

    def _hit_test_region_interior(self, scene_pos):
        """Return the topmost region item whose polygon contains *scene_pos*."""
        for item in reversed(self._annotation_items):
            if not isinstance(item, RegionItem):
                continue
            if not item.boundingRect().contains(scene_pos):
                continue
            if self._point_in_polygon(item.points_list(), scene_pos):
                return item
        return None

    @staticmethod
    def _item_data_obj(item):
        """Return the model object an annotation/region item represents."""
        if isinstance(item, RegionItem):
            return item.region
        return getattr(item, "data_obj", None)

    @staticmethod
    def _item_attr(item):
        """Return the selection attribute ("coords", "baseline" or "region")."""
        if isinstance(item, RegionItem):
            return "region"
        return getattr(item, "points_attr", None)

    def _selected_item(self):
        """Return the annotation/region item that is currently selected, or None."""
        if self._selected_obj is None:
            return None
        for item in self._annotation_items:
            if (self._item_data_obj(item) is self._selected_obj
                    and self._item_attr(item) == self._selected_attr):
                return item
        return None

    def _apply_selection(self, item):
        """
        Select *item* fully: red outline, vertex handles, and properties panel.

        Selection is applied in one place so the visual outline, the handles
        and the panel can never disagree about what is selected.
        """
        self._remove_handles()
        for other in self._annotation_items:
            other.setSelected(other is item)
        self._selected_attr = self._item_attr(item)
        self._selected_obj = self._item_data_obj(item)
        self._show_handles(item)
        self.selection_changed.emit(self._selected_obj)

    def _clear_selection(self):
        """Deselect everything and notify listeners."""
        self._remove_handles()
        for item in self._annotation_items:
            item.setSelected(False)
        self._selected_obj = None
        self._selected_attr = None
        self.selection_changed.emit(None)

    def _apply_click_selection(self, scene_pos):
        """
        Apply click-precedence rules 3–6 at *scene_pos*.

        Only called for a simple click (press and release without dragging);
        a drag is treated as panning and leaves the selection untouched.
        """
        # Rule 3: on the outline of any (non-selected) item → select it.
        target = self._hit_test_annotation(scene_pos)
        if target is not None:
            self._apply_selection(target)
            return

        # Rule 4: inside a line polygon → select that line.
        line_item = self._hit_test_line_interior(scene_pos)
        if line_item is not None:
            self._apply_selection(line_item)
            return

        # Rule 5: inside a region polygon → select that region.
        region_item = self._hit_test_region_interior(scene_pos)
        if region_item is not None:
            self._apply_selection(region_item)
            return

        # Rule 6: nothing hit → deselect everything.
        self._clear_selection()

    # -----------------------------------------------------------------------
    # Mouse interaction
    # -----------------------------------------------------------------------

    def mousePressEvent(self, event):
        """
        Handle clicks for three modes:
          1. Drawing mode (new line creation)
          2. Text mode (click-to-select nearest line)
          3. Segmentation mode (select items, drag handles, add vertices, delete vertices)
        """

        scene_pos = self.mapToScene(event.pos())

        # A new press always starts a fresh delete/pan gesture.
        self._delete_gesture = None
        self._delete_last_vp = None

        # --- Phase 1: two-phase line drawing ---
        if self._drawing_line:
            if event.button() == Qt.MouseButton.LeftButton:
                if self._draw_phase in ("coords", "cut"):
                    self._draw_coords.append((scene_pos.x(), scene_pos.y()))
                    self._update_draw_display()
                elif self._draw_phase == "baseline":
                    self._draw_baseline.append((scene_pos.x(), scene_pos.y()))
                    self._update_draw_display()
                    if len(self._draw_baseline) >= 2:
                        self._finish_draw_baseline()
            elif event.button() == Qt.MouseButton.RightButton:
                if self._draw_phase == "coords":
                    self._confirm_draw_coords()
                elif self._draw_phase == "baseline":
                    self._finish_draw_baseline()
                elif self._draw_phase == "cut":
                    self._finish_draw_cut()
            return

        # --- Text mode: click-detection for nearest line ---
        if self.edit_mode == "text":
            self._press_pos = event.pos()
            super().mousePressEvent(event)
            return

        handle = self._hit_test_handle(event.pos())

        # --- Right-drag or Alt+left-drag deletes the vertices it passes over.
        # A plain click still deletes just the vertex under the cursor.
        is_right = event.button() == Qt.MouseButton.RightButton
        is_alt_left = (event.button() == Qt.MouseButton.LeftButton
                       and bool(event.modifiers() & Qt.KeyboardModifier.AltModifier))
        if is_right or is_alt_left:
            self._delete_gesture = "right" if is_right else "alt"
            self._delete_last_vp = event.pos()
            if handle is not None:
                self._delete_vertex(handle)
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
            event.accept()
            return

        # --- Rule 1: a click inside a handle grabs that handle ---
        if handle is not None:
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            super().mousePressEvent(event)
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            return

        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        selected_item = self._selected_item()

        # --- Rule 2: a press on the selected item's outline adds a vertex and
        # grabs its new handle, so the same press can drag it. When two
        # outlines are within tolerance, the nearest one wins (ties go to the
        # selected item because it is checked by identity here). ---
        target = self._hit_test_annotation(scene_pos)
        if target is not None and target is selected_item:
            pts = selected_item.points_list()
            idx = self._find_closest_segment(pts, scene_pos)
            pts.insert(idx, (scene_pos.x(), scene_pos.y()))
            selected_item.setPath(points_to_path(pts))
            self._show_handles(selected_item)
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            super().mousePressEvent(event)
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            return

        # --- Rules 3–6 are simple-click actions only. Remember the press and
        # pan manually while the button is held; the decision is deferred to
        # mouseReleaseEvent, which applies the rules only if the pointer did
        # not move. ---
        self._pending_click = [scene_pos, event.pos(), event.pos(), False]
        self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        event.accept()

    def mouseMoveEvent(self, event):
        """Pan manually for a pending rules-3–6 press (never selects while dragging)."""
        if self._delete_gesture is not None:
            buttons = event.buttons()
            if not (buttons & (Qt.MouseButton.LeftButton
                               | Qt.MouseButton.RightButton)):
                # The release was lost (e.g. outside the viewport); stop sweeping.
                self._delete_gesture = None
                self._delete_last_vp = None
                self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
            else:
                active = (
                    (self._delete_gesture == "right"
                     and bool(buttons & Qt.MouseButton.RightButton))
                    or (self._delete_gesture == "alt"
                        and bool(buttons & Qt.MouseButton.LeftButton)
                        and bool(event.modifiers() & Qt.KeyboardModifier.AltModifier))
                )
                if active:
                    self._delete_vertices_along(self._delete_last_vp, event.pos())
                self._delete_last_vp = event.pos()
                event.accept()
                return
        if (self._pending_click is not None
                and event.buttons() & Qt.MouseButton.LeftButton):
            delta = event.pos() - self._pending_click[2]
            self._pending_click[2] = event.pos()
            if (event.pos() - self._pending_click[1]).manhattanLength() >= 5:
                self._pending_click[3] = True
            if delta.x():
                hbar = self.horizontalScrollBar()
                hbar.setValue(hbar.value() - delta.x())
            if delta.y():
                vbar = self.verticalScrollBar()
                vbar.setValue(vbar.value() - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        """
        In text mode: detect short clicks (no drag) and find the nearest line.
        In segmentation mode: rules 3–6 fire only for simple clicks; a drag
        that started outside a handle / selected outline is just a pan.
        Always restore arrow cursor.
        """
        if self.edit_mode == "text" and self._press_pos is not None:
            delta = event.pos() - self._press_pos
            self._press_pos = None
            if delta.manhattanLength() < 5:
                scene_pos = self.mapToScene(event.pos())
                line = self._find_nearest_line(scene_pos)
                self._selected_obj = line
                self.selection_changed.emit(line)
                super().mouseReleaseEvent(event)
                self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
                return

        if self._delete_gesture is not None:
            self._delete_gesture = None
            self._delete_last_vp = None
            self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return

        if self._pending_click is not None:
            scene_pos, _press_view_pos, _last_view_pos, moved = self._pending_click
            self._pending_click = None
            if not moved:
                self._apply_click_selection(scene_pos)
            self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return

        super().mouseReleaseEvent(event)
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
