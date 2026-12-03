"""
Data model classes for PAGE XML (http://schema.primaresearch.org/PAGE/gts/pagecontent/2019-07-15).

The model uses lxml for parsing and round-trip serialisation.  Python objects hold
the data in-memory; _from_elem() / _to_elem() bridge to/from XML.  Only TextRegion
and TextLine are actively used — Word and Glyph classes exist but are dead code.
"""

from pathlib import Path
import math
import shapely
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union, nearest_points, split as shapely_split
import unicodedata
import lxml.etree as ET

PAGE_NS = "http://schema.primaresearch.org/PAGE/gts/pagecontent/2019-07-15"


# ---------------------------------------------------------------------------
# Coordinate helpers
# ---------------------------------------------------------------------------

def parse_points(s):
    """Convert a PAGE XML points attribute like "100,200 150,250" into a list of (x, y) floats."""
    return [tuple(map(float, p.split(","))) for p in s.split()]

def format_points(points):
    """Inverse of parse_points — writes integer coords without ".0" for whole numbers."""
    return " ".join(f"{int(x)},{int(y)}" for x, y in points)

def clean_points(points, tolerance):
    """
    Simplify polygon with the Douglas-Peucker algorithm.
    """
    return list(shapely.simplify(
        Polygon(points),
        tolerance=tolerance
    ).exterior.coords)


def stitch_polygons(pts_a, pts_b):
    """
    Merge two polygon outlines into one composite polygon.
    """
    poly_a = Polygon(pts_a)
    poly_b = Polygon(pts_b)
    if poly_a.intersects(poly_b):
        return list(poly_a.union(poly_b).exterior.coords)
    else:
        # TODO: This only works for horizontal scripts.
        p1, p2 = nearest_points(poly_a, poly_b)
        p1 = (p1.x, poly_a.centroid.y)
        p2 = (p2.x, poly_b.centroid.y)
        bridge = LineString([ p1, p2 ]).buffer(
            min(poly_a.area / poly_a.length, poly_b.area / poly_b.length),
            cap_style='square'
        )
        return list(unary_union([ poly_a, poly_b, bridge ]).exterior.coords)


# ---------------------------------------------------------------------------
# Polygon splitting helpers (used by the split line / split region feature)
# ---------------------------------------------------------------------------

def _as_polygon(points):
    """Build a non-empty, valid Polygon from *points*, or return None."""
    if not points or len(points) < 3:
        return None
    poly = Polygon(points)
    if not poly.is_valid:
        poly = poly.buffer(0)
    if poly.is_empty or poly.area <= 0:
        return None
    if poly.geom_type == "MultiPolygon":
        poly = max(poly.geoms, key=lambda g: g.area)
    return poly


def _extend_cut_line(cut_points, polygon):
    """
    Extend an open cut polyline beyond *polygon*'s bounds.

    A user usually draws the cut only across the polygon's interior.  Stretching
    both ends along the first/last segment direction guarantees the line fully
    crosses the polygon, which is what Shapely's split() requires.
    """
    cleaned = []
    for p in cut_points or []:
        xy = (float(p[0]), float(p[1]))
        if not cleaned or xy != cleaned[-1]:
            cleaned.append(xy)
    if len(cleaned) < 2:
        return None
    if polygon is None:
        return LineString(cleaned)

    minx, miny, maxx, maxy = polygon.bounds
    reach = math.hypot(maxx - minx, maxy - miny) * 2 + 1.0

    x0, y0 = cleaned[0]
    x1, y1 = cleaned[1]
    dx, dy = x0 - x1, y0 - y1
    norm = math.hypot(dx, dy) or 1.0
    start = (x0 + dx / norm * reach, y0 + dy / norm * reach)

    xn, yn = cleaned[-1]
    xp, yp = cleaned[-2]
    dx, dy = xn - xp, yn - yp
    norm = math.hypot(dx, dy) or 1.0
    end = (xn + dx / norm * reach, yn + dy / norm * reach)

    return LineString([start] + cleaned + [end])


def _line_parts(geom):
    """Flatten a Shapely geometry into its LineString components."""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "LineString":
        return [geom] if len(geom.coords) >= 2 else []
    if hasattr(geom, "geoms"):
        parts = []
        for g in geom.geoms:
            parts.extend(_line_parts(g))
        return parts
    return []


def _polygon_parts(geom):
    """Flatten a Shapely geometry into its non-empty Polygon components."""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom] if geom.area > 0 else []
    if hasattr(geom, "geoms"):
        parts = []
        for g in geom.geoms:
            parts.extend(_polygon_parts(g))
        return parts
    return []


def _reading_order(geom):
    """Sort key that puts the top-most (then left-most) piece first."""
    c = geom.centroid
    return (c.y, c.x)


def split_polygon(pts, cut_pts):
    """
    Split a polygon outline *pts* along the open cut polyline *cut_pts*.

    Returns two closed coordinate lists in reading order (top/left first), or
    None when the cut does not divide the polygon into exactly two pieces.
    """
    poly = _as_polygon(pts)
    if poly is None:
        return None
    cutter = _extend_cut_line(cut_pts, poly)
    if cutter is None:
        return None
    try:
        result = shapely_split(poly, cutter)
    except Exception:
        return None
    parts = _polygon_parts(result)
    if len(parts) != 2:
        return None
    parts.sort(key=_reading_order)
    halves = []
    for part in parts:
        coords = list(part.exterior.coords)
        if coords[0] != coords[-1]:
            coords.append(coords[0])
        halves.append(coords)
    return halves[0], halves[1]


def clip_baseline(baseline, coords_a, coords_b, cut_pts=None):
    """
    Split an open baseline polyline into the pieces belonging to two halves.

    When *cut_pts* is supplied the baseline is split by the same extended cut;
    each resulting piece is assigned to the half polygon that contains its
    midpoint (falling back to the nearest half).  Returns
    ``(baseline_a, baseline_b)``.
    """
    if not baseline or len(baseline) < 2:
        return [], []
    poly_a = _as_polygon(coords_a)
    poly_b = _as_polygon(coords_b)
    if poly_a is None or poly_b is None:
        return list(baseline), []
    halves = [poly_a, poly_b]

    ref = LineString(baseline)
    pieces = [ref]
    if cut_pts:
        cutter = _extend_cut_line(cut_pts, poly_a.union(poly_b))
        if cutter is not None:
            try:
                pieces = _line_parts(shapely_split(ref, cutter)) or [ref]
            except Exception:
                pieces = [ref]

    buckets = [[], []]
    for piece in pieces:
        rep = piece.interpolate(0.5, normalized=True)
        target = None
        for i, half in enumerate(halves):
            if half.covers(rep):
                target = i
                break
        if target is None:
            target = min(range(2), key=lambda i: halves[i].distance(rep))
        buckets[target].append(piece)

    def combine(parts):
        parts.sort(key=lambda g: ref.project(g.interpolate(0.5, normalized=True)))
        points = []
        for part in parts:
            coords = list(part.coords)
            if points and points[-1] == coords[0]:
                coords = coords[1:]
            points.extend(coords)
        return points

    return combine(buckets[0]), combine(buckets[1])


def split_line_geometry(line, cut_pts):
    """
    Split *line*'s coords and baseline along *cut_pts*.

    Returns ``[(coords_a, baseline_a), (coords_b, baseline_b)]`` in reading
    order, or None when the cut does not divide the coords polygon in two.
    """
    halves = split_polygon(line.coords, cut_pts)
    if halves is None:
        return None
    coords_a, coords_b = halves
    baseline_a, baseline_b = clip_baseline(
        line.baseline, coords_a, coords_b, cut_pts
    )
    return [(coords_a, baseline_a), (coords_b, baseline_b)]


def line_belongs_to_half(line, coords_a, coords_b):
    """
    Return 0 or 1 for the half polygon that *line* geometrically belongs to.

    The line whose coords overlap a half the most wins; when a line does not
    overlap either half its representative point (or nearest half) decides.
    """
    poly_a = _as_polygon(coords_a)
    poly_b = _as_polygon(coords_b)
    line_poly = _as_polygon(line.coords)
    if line_poly is not None and poly_a is not None and poly_b is not None:
        area_a = line_poly.intersection(poly_a).area
        area_b = line_poly.intersection(poly_b).area
        if area_a or area_b:
            return 0 if area_a >= area_b else 1
        rep = line_poly.representative_point()
    else:
        src = line.coords or line.baseline
        if not src:
            return 0
        rep = Point(src[len(src) // 2])

    halves = [poly_a, poly_b]
    for i, half in enumerate(halves):
        if half is not None and half.covers(rep):
            return i
    if halves[0] is None:
        return 1
    if halves[1] is None:
        return 0
    return 0 if halves[0].distance(rep) <= halves[1].distance(rep) else 1


# ---------------------------------------------------------------------------
# Sequence helper functions
# ---------------------------------------------------------------------------

PUA_BASE = 0xE000  # start of the Unicode Private Use Area


def encode_text(text, sequences, separator):
    """
    Display text -> stored text: bare sequences become PUA chars, and any
    disambiguation separators are removed so only genuine ligatures stay encoded.
    """
    if not text:
        return text
    if sequences and separator:
        for i, seq in enumerate(sequences):
            text = text.replace(seq, chr(PUA_BASE + i))
            text = text.replace(seq[0] + separator + seq[1], seq)
    return text


def decode_text(text, sequences, separator=""):
    """
    Stored text -> display text: literal sequences get the separator inserted
    (so they are not mistaken for ligatures), PUA chars go back to sequences.
    """
    if not text:
        return text
    if sequences and separator:
        for i, seq in enumerate(sequences):
            text = text.replace(seq, seq[0] + separator + seq[1])
            text = text.replace(chr(PUA_BASE + i), seq)
    return text

# ---------------------------------------------------------------------------
# Data model classes
# ---------------------------------------------------------------------------


class PageTextLine:
    """
    A single text line: polygon outline, baseline, and OCR text.
    """
    def __init__(self, elem=None):
        self.id = ""
        self.coords = []      # list of (x, y) tuples — closed polygon
        self.baseline = []    # list of (x, y) tuples — open polyline
        self.text = ""        # Unicode (OCR) text
        if elem is not None:
            self._from_elem(elem)

    def _from_elem(self, elem):
        self.id = elem.get("id", "")
        c = elem.find(f"{{{PAGE_NS}}}Coords")
        if c is not None:
            self.coords = parse_points(c.get("points", ""))
        bl = elem.find(f"{{{PAGE_NS}}}Baseline")
        if bl is not None:
            self.baseline = parse_points(bl.get("points", ""))
        te = elem.find(f"{{{PAGE_NS}}}TextEquiv")
        if te is not None:
            u = te.find(f"{{{PAGE_NS}}}Unicode")
            if u is not None and u.text:
                self.text = u.text

    def _to_elem(self, parent, sequences=None, separator=""):
        e = ET.SubElement(parent, f"{{{PAGE_NS}}}TextLine")
        if self.id:
            e.set("id", self.id)
        c = ET.SubElement(e, f"{{{PAGE_NS}}}Coords")
        c.set("points", format_points(self.coords))
        bl = ET.SubElement(e, f"{{{PAGE_NS}}}Baseline")
        bl.set("points", format_points(self.baseline))
        te = ET.SubElement(e, f"{{{PAGE_NS}}}TextEquiv")
        u = ET.SubElement(te, f"{{{PAGE_NS}}}Unicode")
        u.text = encode_text(self.text, sequences, separator)
        return e


class PageRegion:
    """
    A text region containing a list of text lines.
    Type is parsed from the optional `custom` attribute (Kraken convention).
    """
    def __init__(self, elem=None):
        self.id = ""
        self.type = ""
        self.coords = []
        self.text = ""
        self.lines = []
        if elem is not None:
            self._from_elem(elem)

    def _from_elem(self, elem):
        self.id = elem.get("id", "")
        # Kraken stores the region type inside the `custom` attribute:
        #   custom="type {type:heading;}"
        custom = elem.get("custom", "")
        if "type {type:" in custom:
            self.type = custom.split("type {type:")[1].split("}")[0]
        c = elem.find(f"{{{PAGE_NS}}}Coords")
        if c is not None:
            self.coords = parse_points(c.get("points", ""))
        te = elem.find(f"{{{PAGE_NS}}}TextEquiv")
        if te is not None:
            u = te.find(f"{{{PAGE_NS}}}Unicode")
            if u is not None and u.text:
                self.text = u.text
        for tl in elem.findall(f"{{{PAGE_NS}}}TextLine"):
            self.lines.append(PageTextLine(tl))

    def _to_elem(self, parent, sequences=None, separator=""):
        e = ET.SubElement(parent, f"{{{PAGE_NS}}}TextRegion")
        if self.id:
            e.set("id", self.id)
        if self.type:
            e.set("custom", f"type {{type:{self.type};}}")
        c = ET.SubElement(e, f"{{{PAGE_NS}}}Coords")
        c.set("points", format_points(self.coords))
        for tl in self.lines:
            tl._to_elem(e, sequences, separator)
        return e

    # ---- Region-level operations (move / merge / delete lines) -------------

    def merge_with_next_line(self, line):
        """Merge *line* with the line immediately after it in self.lines."""
        idx = self.lines.index(line)
        if idx >= len(self.lines) - 1:
            return False
        next_line = self.lines[idx + 1]
        merged = stitch_polygons(line.coords, next_line.coords)
        # Rotate so the first point of the first line stays first in the merged polygon
        first_pt = line.coords[0]
        try:
            rot = merged.index(first_pt)
        except ValueError:
            rot = 0
        line.coords = merged[rot:] + merged[:rot]
        if line.coords[-1] != line.coords[0]:
            line.coords.append(line.coords[0])
        if line.baseline and next_line.baseline:
            line.baseline = [line.baseline[0], next_line.baseline[-1]]
        elif next_line.baseline:
            line.baseline = list(next_line.baseline)
        if line.text or next_line.text:
            line.text = (line.text + " " + next_line.text).strip()
        self.lines.pop(idx + 1)
        return True

    def move_line(self, line, direction):
        """Swap *line* with the following or preceding line in the list.

        *direction*: "up" or "down"
        """
        # Retrieve index of line to be moved.
        idx = self.lines.index(line)
        # Parse direction string.
        if direction == "up":
            new_idx = idx - 1
        elif direction == "down":
            new_idx = idx + 1
        else:
            raise ValueError(f"Unsupported direction {direction}.")
        # Bounds reached, abort.
        if not (0 <= new_idx < len(self.lines)):
            return False
        # Swap lines.
        self.lines[idx], self.lines[new_idx] = self.lines[new_idx], self.lines[idx]
        return True

    def delete_line(self, line):
        """Remove *line* from self.lines."""
        if line not in self.lines:
            return False
        self.lines.remove(line)
        return True

    def move_line_to(self, line, index):
        """Move *line* to the 0-based position *index* (clamped)."""
        if line not in self.lines:
            return False
        cur = self.lines.index(line)
        index = max(0, min(index, len(self.lines) - 1))
        if index == cur:
            return False
        self.lines.remove(line)
        self.lines.insert(index, line)
        return True

    def change_region_of_line(self, line, other_region):
        if line not in self.lines:
            return False
        if other_region == self:
            return False
        other_region.lines.append(line)
        self.lines.remove(line)
        return True

class PageDocument:
    """
    Top-level document that wraps the lxml tree and provides load/save.
    Holds the image metadata and a list of PageRegion objects.
    """
    def __init__(self):
        self.tree = None
        self.filepath = ""
        self.image_filename = ""
        self.image_width = 0
        self.image_height = 0
        self.regions = []

    def move_region(self, region, direction):
        """Swap *region* with the following or preceding region in the list.

        *direction*: "up" or "down"
        """
        if region not in self.regions:
            return False
        idx = self.regions.index(region)
        if direction == "up":
            new_idx = idx - 1
        elif direction == "down":
            new_idx = idx + 1
        else:
            raise ValueError(f"Unsupported direction {direction}.")
        if not (0 <= new_idx < len(self.regions)):
            return False
        self.regions[idx], self.regions[new_idx] = self.regions[new_idx], self.regions[idx]
        return True

    def load(self, filepath, sequences=None, separator=""):
        """Parse a PAGE XML file from disk and populate the data model."""
        self.filepath = filepath
        self.tree = ET.parse(filepath)
        root = self.tree.getroot()
        page = root.find(f"{{{PAGE_NS}}}Page")
        if page is None:
            raise ValueError("No <Page> element found")
        self.image_filename = page.get("imageFilename", "")
        self.image_width = int(page.get("imageWidth", 0))
        self.image_height = int(page.get("imageHeight", 0))
        self.regions = []
        for r in page.findall(f"{{{PAGE_NS}}}TextRegion"):
            self.regions.append(PageRegion(r))
        # Restore PUA chars back to sequences and disambiguate literal occurrences
        if sequences:
            for r in self.regions:
                r.text = decode_text(r.text, sequences, separator)
                for l in r.lines:
                    l.text = decode_text(l.text, sequences, separator)

    def resolve_image_path(self):
        """
        Resolve the image filename to an absolute path.
        Tries XML-relative first, falls back to CWD-relative.
        """
        xml_dir = Path(self.filepath).resolve().parent
        img = Path(self.image_filename)
        if img.is_absolute():
            return str(img)
        candidate = (xml_dir / img).resolve()
        if candidate.exists():
            return str(candidate)
        return str((Path.cwd() / img).resolve())

    @property
    def all_lines(self):
        """Flattened list of every PageTextLine across all regions."""
        return [l for r in self.regions for l in r.lines]

    def save(self, filepath=None, normalisation="None", sequences=None, separator=""):
        """
        Serialize the in-memory model back to XML.
        Strips old <TextRegion> elements from the tree and re-creates them from
        the model.  Text is normalized before writing according to the settings.
        Registered sequences are encoded as Private Use Area chars on write;
        disambiguation separators are removed so only genuine ligatures stay PUA.
        """
        if filepath:
            self.filepath = filepath
        if self.tree is None:
            return
        # Optionally normalise all text before writing
        if normalisation != "None":
            for r in self.regions:
                for l in r.lines:
                    if l.text:
                        l.text = unicodedata.normalize(normalisation, l.text)
        root = self.tree.getroot()
        page = root.find(f"{{{PAGE_NS}}}Page")
        if page is None:
            return
        # Remove old regions from the XML tree
        for r in page.findall(f"{{{PAGE_NS}}}TextRegion"):
            page.remove(r)
        # Write back from the model
        for r in self.regions:
            r._to_elem(page, sequences, separator)
        self.tree.write(self.filepath, xml_declaration=True, encoding="UTF-8", pretty_print=True)
