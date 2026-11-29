"""Locate supplier values in a bounded subset of text PDF layouts."""

import ctypes
import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from io import BytesIO
from itertools import chain, islice, pairwise
from math import ceil, isfinite
from typing import Literal

import pypdfium2 as pdfium
from PIL import Image, ImageDraw

Box = tuple[float, float, float, float]
LabelLookup = Callable[[str], str | None]

_ALIGN = 1.25
_MIN_RULE = 12
_MAX_PAGE_OBJECTS = 7000
_MAX_PATH_SEGMENTS = 16_000
_MAX_RULES = 800
_MAX_COLUMNS = 24
_MAX_OBSERVATIONS = 12
_RASTER_GRID_SIDE = 900
_LABELED_TEXT = re.compile(r"^\s*([^:：]{1,64})[:：](.*)$")


class LayoutLimit(ValueError):
    pass


@dataclass(frozen=True)
class Span:
    text: str
    bounds: Box
    method: Literal["deterministic", "ocr"] = "deterministic"
    confidence: float | None = None


@dataclass(frozen=True)
class Rule:
    direction: Literal["h", "v"]
    axis: float
    start: float
    end: float


@dataclass(frozen=True)
class PageLayout:
    width: float
    height: float
    spans: tuple[Span, ...]
    rules: tuple[Rule, ...]
    images: tuple[Box, ...] = ()
    rule_tolerance: float = _ALIGN
    ocr_clearance: float = 0

    def normalize(self, bounds: Box) -> list[float]:
        left, top, right, bottom = bounds
        return [left / self.width, top / self.height, right / self.width, bottom / self.height]


@dataclass(frozen=True)
class LocatedField:
    field: str
    label: str
    value: str
    source: Span
    column: int
    review_issue_index: int | None = None


@dataclass(frozen=True)
class LayoutIssue:
    code: str
    message: str
    observations: tuple[Span, ...]
    field: str | None = None


@dataclass(frozen=True)
class LayoutRecord:
    position: str
    fields: tuple[LocatedField, ...]
    issues: tuple[LayoutIssue, ...] = ()


@dataclass(frozen=True)
class ParsedLayout:
    kind: Literal["grid", "parallel", "labeled"]
    records: tuple[LayoutRecord, ...]


def _line_rule(start: tuple[float, float], end: tuple[float, float]) -> Rule | None:
    x1, y1 = start
    x2, y2 = end
    if abs(y1 - y2) <= _ALIGN and abs(x2 - x1) >= _MIN_RULE:
        return Rule("h", (y1 + y2) / 2, min(x1, x2), max(x1, x2))
    if abs(x1 - x2) <= _ALIGN and abs(y2 - y1) >= _MIN_RULE:
        return Rule("v", (x1 + x2) / 2, min(y1, y2), max(y1, y2))
    return None


def _path_rules(obj: pdfium.PdfObject, count: int, left: float, top: float) -> Iterator[Rule]:
    raw = pdfium.raw
    fill, stroke = ctypes.c_int(), ctypes.c_int()
    if not raw.FPDFPath_GetDrawMode(obj, ctypes.byref(fill), ctypes.byref(stroke)) or not stroke.value:
        return
    matrix = obj.get_matrix()
    previous = origin = None
    for index in range(count):
        segment = raw.FPDFPath_GetPathSegment(obj, index)
        x, y = ctypes.c_float(), ctypes.c_float()
        if not segment or not raw.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
            return
        px, py = matrix.on_point(x.value, y.value)
        if not (isfinite(px) and isfinite(py)):
            return
        point = px - left, top - py
        kind = raw.FPDFPathSegment_GetType(segment)
        if kind == raw.FPDF_SEGMENT_MOVETO:
            origin = point
        elif kind == raw.FPDF_SEGMENT_LINETO and previous is not None:
            rule = _line_rule(previous, point)
            if rule is not None:
                yield rule
        if raw.FPDFPathSegment_GetClose(segment) and origin is not None:
            rule = _line_rule(point, origin)
            if rule is not None:
                yield rule
        previous = point


def capture_layout(page: pdfium.PdfPage, text_page: pdfium.PdfTextPage) -> PageLayout | None:
    """Snapshot top-level page geometry. The caller holds the PDFium lock."""
    raw = pdfium.raw
    if page.get_rotation():
        return None
    left, bottom, right, top = page.get_bbox()
    width, height = right - left, top - bottom
    if not all(map(isfinite, (left, top, width, height))) or min(width, height) <= 0:
        return None
    if raw.FPDFPage_CountObjects(page) > _MAX_PAGE_OBJECTS:
        raise LayoutLimit("The PDF page exceeds the layout object limit")
    spans = []
    rules = []
    images = []
    segment_count = 0
    for obj in page.get_objects(
        filter=[raw.FPDF_PAGEOBJ_TEXT, raw.FPDF_PAGEOBJ_PATH, raw.FPDF_PAGEOBJ_IMAGE],
        max_depth=1,
        textpage=text_page,
    ):
        if obj.type == raw.FPDF_PAGEOBJ_PATH:
            count = max(0, raw.FPDFPath_CountSegments(obj))
            segment_count += count
            if segment_count > _MAX_PATH_SEGMENTS:
                raise LayoutLimit("The PDF page exceeds the layout path limit")
            rules.extend(_path_rules(obj, count, left, top))
            if len(rules) > _MAX_RULES:
                raise LayoutLimit("The PDF page exceeds the layout rule limit")
            continue
        x1, y1, x2, y2 = obj.get_bounds()
        if not all(map(isfinite, (x1, y1, x2, y2))):
            continue
        bounds = max(0, x1 - left), max(0, top - y2), min(width, x2 - left), min(height, top - y1)
        if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            continue
        if obj.type == raw.FPDF_PAGEOBJ_IMAGE:
            images.append(bounds)
        elif text := obj.extract().strip():
            spans.append(Span(text, bounds))
    return PageLayout(width, height, tuple(spans), tuple(rules), tuple(images))


def raster_layout(image: bytes, page: PageLayout | None) -> PageLayout:
    """Collect uninterrupted long raster rules on an axis-aligned page."""
    with BytesIO(image) as stream, Image.open(stream) as rendered, rendered.convert("L") as grayscale:
        width, height = (page.width, page.height) if page else rendered.size
        grayscale.thumbnail((_RASTER_GRID_SIDE, _RASTER_GRID_SIDE), Image.Resampling.BOX)
        tolerance = max(_ALIGN, 3 * max(width / grayscale.width, height / grayscale.height))
        with grayscale.point(lambda value: 1 if value < 165 else 0) as dark:
            rules = _raster_rules(dark, width, height, "h")
            with dark.transpose(Image.Transpose.TRANSPOSE) as rotated:
                rules.extend(_raster_rules(rotated, height, width, "v"))
    if len(rules) > _MAX_RULES:
        raise LayoutLimit("The scanned PDF page exceeds the layout rule limit")
    return PageLayout(width, height, (), tuple(rules), rule_tolerance=tolerance)


def grid_ocr_image(image: bytes, layout: PageLayout) -> tuple[bytes, PageLayout]:
    """Suppress only confirmed grid strokes on a derivative at original coordinates."""
    grids = list(_grid_candidates(layout))
    if len(grids) != 1:
        return image, layout
    xs, ys = grids[0]
    tolerance = layout.rule_tolerance
    with BytesIO(image) as source, Image.open(source) as original, original.convert("L") as raster, BytesIO() as output:
        x_scale, y_scale = raster.width / layout.width, raster.height / layout.height
        draw = ImageDraw.Draw(raster)
        for x in xs:
            draw.line(
                (x * x_scale, (ys[0] - tolerance) * y_scale, x * x_scale, (ys[-1] + tolerance) * y_scale),
                fill=255,
                width=2 * ceil(tolerance * x_scale / 2) + 1,
            )
        for y in ys:
            draw.line(
                ((xs[0] - tolerance) * x_scale, y * y_scale, (xs[-1] + tolerance) * x_scale, y * y_scale),
                fill=255,
                width=2 * ceil(tolerance * y_scale / 2) + 1,
            )
        raster.save(output, format="PNG")
        # A truncated OCR token at the cleared stroke must not count as a cell value.
        clearance = tolerance + max(1 / x_scale, 1 / y_scale)
        return output.getvalue(), replace(layout, ocr_clearance=clearance)


def _raster_rules(dark: Image.Image, long_side: float, short_side: float, direction: Literal["h", "v"]) -> list[Rule]:
    width, height = dark.size
    pixels = dark.tobytes()
    across, down = long_side / width, short_side / height
    minimum_run = max(12, int(width * 0.09))
    pattern = re.compile(rb"\x01{" + str(minimum_run).encode("ascii") + rb",}")
    maximum_stroke = max(3, min(8, height // 75))
    strokes: list[tuple[int, int, int]] = []
    rules = []
    raw_count = 0

    def finish(first_row: int, after_last_row: int, start: int, end: int) -> None:
        if after_last_row - first_row <= maximum_stroke:
            rules.append(Rule(direction, (first_row + after_last_row) * down / 2, start * across, end * across))

    for index in range(height):
        previous = strokes
        strokes = []
        for run in pattern.finditer(pixels, index * width, (index + 1) * width):
            raw_count += 1
            if raw_count > _MAX_RULES * 3:
                raise LayoutLimit("The scanned PDF page exceeds the raster-line budget")
            start, end = run.start() - index * width, run.end() - index * width
            match = next(
                (
                    number
                    for number, (_, previous_start, previous_end) in enumerate(previous)
                    if abs(start - previous_start) <= 2 and abs(end - previous_end) <= 2
                ),
                None,
            )
            first, previous_start, previous_end = previous.pop(match) if match is not None else (index, start, end)
            strokes.append((first, min(start, previous_start), max(end, previous_end)))
        for first, start, end in previous:
            finish(first, index, start, end)
    for first, start, end in strokes:
        finish(first, height, start, end)
    return rules


def _rows(spans: Iterable[Span]) -> Iterator[list[Span]]:
    def center(span: Span) -> float:
        return (span.bounds[1] + span.bounds[3]) / 2

    row: list[Span] = []
    for span in sorted(spans, key=center):
        if row and abs(center(span) - center(row[0])) > max(2, (row[0].bounds[3] - row[0].bounds[1]) * 0.45):
            yield sorted(row, key=lambda cell: cell.bounds[0])
            row = []
        row.append(span)
    if row:
        yield sorted(row, key=lambda cell: cell.bounds[0])


def _combined(spans: Iterable[Span]) -> Span:
    rows = list(_rows(spans))
    seen = [part for row in rows for part in row]
    ocr = [part for part in seen if part.method == "ocr"]
    scores = [part.confidence for part in ocr if part.confidence is not None]
    return Span(
        "\n".join(" ".join(part.text for part in row) for row in rows),
        (
            min(part.bounds[0] for part in seen),
            min(part.bounds[1] for part in seen),
            max(part.bounds[2] for part in seen),
            max(part.bounds[3] for part in seen),
        ),
        "ocr" if ocr else "deterministic",
        min(scores) if scores else None,
    )


def _issue(code: str, message: str, seen: Iterable[Span], field: str | None = None) -> LayoutIssue:
    return LayoutIssue(code, message, tuple(islice(seen, _MAX_OBSERVATIONS)), field)


def _merged_rules(rules: Iterable[Rule]) -> list[Rule]:
    groups: list[list[Rule]] = []
    for rule in sorted(rules, key=lambda rule: (rule.direction, rule.axis)):
        if not groups or rule.direction != groups[-1][0].direction or rule.axis - groups[-1][0].axis > _ALIGN:
            groups.append([])
        groups[-1].append(rule)
    merged: list[Rule] = []
    for group in groups:
        axis = sum(rule.axis for rule in group) / len(group)
        intervals = sorted(group, key=lambda rule: rule.start)
        active = Rule(group[0].direction, axis, intervals[0].start, intervals[0].end)
        for rule in intervals[1:]:
            if rule.start <= active.end + _ALIGN:
                active = Rule(active.direction, axis, active.start, max(active.end, rule.end))
            else:
                merged.append(active)
                active = Rule(group[0].direction, axis, rule.start, rule.end)
        merged.append(active)
    return merged


def _grid_candidates(layout: PageLayout) -> Iterator[tuple[list[float], list[float]]]:
    horizontal: dict[tuple[int, int], list[Rule]] = defaultdict(list)
    vertical = []
    tolerance = layout.rule_tolerance
    for rule in _merged_rules(layout.rules):
        if rule.direction == "h":
            horizontal[round(rule.start / tolerance), round(rule.end / tolerance)].append(rule)
        else:
            vertical.append(rule)
    for group in horizontal.values():
        if len(group) < 3:
            continue
        start, end = group[0].start, group[0].end
        ys = sorted(rule.axis for rule in group)
        xs = sorted(
            rule.axis
            for rule in vertical
            if start - tolerance <= rule.axis <= end + tolerance
            and rule.start <= ys[0] + tolerance
            and rule.end >= ys[-1] - tolerance
        )
        if (
            3 <= len(xs) <= _MAX_COLUMNS + 1
            and abs(xs[0] - start) <= tolerance
            and abs(xs[-1] - end) <= tolerance
            and min(right - left for left, right in pairwise(xs)) >= _MIN_RULE
            and min(bottom - top for top, bottom in pairwise(ys)) >= _MIN_RULE
        ):
            yield xs, ys


@dataclass
class _GridText:
    cells: dict[tuple[int, int], list[Span]]
    crossing: dict[int, list[tuple[int, Span]]]


def _grid_text(layout: PageLayout, xs: list[float], ys: list[float]) -> _GridText:
    cells: dict[tuple[int, int], list[Span]] = defaultdict(list)
    crossing: dict[int, list[tuple[int, Span]]] = defaultdict(list)
    for span in layout.spans:
        left, top, right, bottom = span.bounds
        margin = layout.ocr_clearance if span.method == "ocr" and layout.ocr_clearance else -_ALIGN
        row = bisect_right(ys, (top + bottom) / 2) - 1
        col = bisect_right(xs, (left + right) / 2) - 1
        inside = (
            0 <= row < len(ys) - 1
            and 0 <= col < len(xs) - 1
            and left >= xs[col] + margin
            and right <= xs[col + 1] - margin
            and top >= ys[row] + margin
            and bottom <= ys[row + 1] - margin
        )
        if not inside:
            # A crossing run can invalidate every cell it touches, including its neighbor.
            for touched_row in range(max(0, bisect_right(ys, top) - 1), min(len(ys) - 1, bisect_right(ys, bottom))):
                for touched_col in range(max(0, bisect_right(xs, left) - 1), min(len(xs) - 1, bisect_right(xs, right))):
                    crossing[touched_row].append((touched_col, span))
        else:
            cells[row, col].append(span)
    return _GridText(cells, crossing)


def _grid_rows(
    grid: _GridText, headings: list[Span | None], mapped: list[str | None], row_count: int, lookup: LabelLookup
) -> Iterator[LayoutRecord]:
    for row in range(1, row_count):
        positions = [grid.cells[row, col] for col in range(len(headings))]
        crossing = grid.crossing[row]
        if not any(positions) and not crossing:
            continue
        cells = [_combined(spans) if spans else None for spans in positions]
        header = [lookup(" ".join(cell.text.splitlines())) if cell else None for cell in cells]
        if "name" in header and len(set(header) - {None}) >= 2 and not crossing:
            if header == mapped:
                continue
            remainder = (
                span
                for following in range(row + 1, row_count)
                for col in range(len(headings))
                for span in grid.cells[following, col]
            )
            issue = _issue(
                "pdf_changed_table_header",
                "A table section changes its field headings and needs separate review.",
                chain((cell for cell in cells if cell), remainder),
            )
            yield LayoutRecord(f"table=1;row={row + 1}", (), (issue,))
            break
        candidates: dict[str, list[LocatedField]] = defaultdict(list)
        issues = []
        crossed = {col for col, _ in crossing}
        if crossing:
            issues.append(
                _issue(
                    "pdf_crossing_cell",
                    "Text crosses a ruled table boundary.",
                    dict.fromkeys(span for _, span in crossing),
                )
            )
        for col, (cell, field, heading) in enumerate(zip(cells, mapped, headings, strict=True)):
            if cell is None or col in crossed:
                continue
            if field is None or heading is None:
                observations = (heading, cell) if heading is not None else (cell,)
                issues.append(_issue("pdf_unmapped_column", "The table column has no recognized header.", observations))
                continue
            candidates[field].append(LocatedField(field, heading.text, " ".join(cell.text.splitlines()), cell, col + 1))
        fields = []
        for field, readings in candidates.items():
            if mapped.count(field) > 1:
                issue_index = len(issues)
                issues.append(
                    _issue(
                        "pdf_duplicate_header",
                        "More than one table column uses this field header.",
                        chain(
                            (
                                heading
                                for heading, key in zip(headings, mapped, strict=True)
                                if heading and key == field and (heading.method == "ocr" or len(readings) == 1)
                            ),
                            (reading.source for reading in readings),
                        ),
                        field,
                    )
                )
                if field != "name" and not crossing:
                    unique = {reading.value: reading for reading in readings}
                    fields.extend(replace(reading, review_issue_index=issue_index) for reading in unique.values())
            else:
                reading = readings[0]
                heading = headings[reading.column - 1]
                if heading is not None and heading.method == "ocr":
                    reading = replace(reading, review_issue_index=len(issues))
                    issues.append(
                        _issue(
                            "pdf_ocr_table_header",
                            "Confirm the transcribed column heading and its cell value in the original.",
                            (heading, reading.source),
                            field,
                        )
                    )
                fields.append(reading)
        if not any(field.field == "name" for field in fields):
            seen = (span for cell in positions for span in cell)
            issues.append(
                _issue("pdf_row_missing_name", "The table row has no unambiguous product name.", seen, "name")
            )
            fields = []
        yield LayoutRecord(f"table=1;row={row + 1}", tuple(fields), tuple(issues))


def _grid_layout(layout: PageLayout, lookup: LabelLookup, seen_table: bool) -> ParsedLayout | None:
    candidates = list(_grid_candidates(layout))
    anchored = []
    candidate_has_labels = False
    for xs, ys in candidates:
        grid = _grid_text(layout, xs, ys)
        headings = [None if not grid.cells[0, col] else _combined(grid.cells[0, col]) for col in range(len(xs) - 1)]
        mapped = [lookup(" ".join(heading.text.splitlines())) if heading else None for heading in headings]
        candidate_has_labels |= any(mapped)
        if "name" in mapped and len(set(mapped) - {None}) >= 2 and not grid.crossing[0]:
            anchored.append((grid, headings, mapped, len(ys) - 1))
    if len(anchored) == 1 and len(candidates) == 1:
        records = tuple(_grid_rows(*anchored[0], lookup))
        if records:
            return ParsedLayout("grid", records)
    elif not anchored and not candidate_has_labels and not (seen_table and candidates):
        return None
    issue = _issue(
        "unanchored_pdf_table",
        "The page needs one ruled table with its own unambiguous product header and records.",
        layout.spans,
    )
    return ParsedLayout("grid", (LayoutRecord("table=1;row=1", (), (issue,)),))


def _labeled(span: Span, lookup: LabelLookup) -> tuple[str | None, str, str]:
    match = _LABELED_TEXT.match(span.text)
    if match is None:
        return None, "", ""
    label, value = match.groups()
    return lookup(label), label.strip(), value.strip()


def has_ruled_grid(layout: PageLayout) -> bool:
    return next(_grid_candidates(layout), None) is not None


def image_field_regions(layout: PageLayout, lookup: LabelLookup, limit: int) -> tuple[Box, ...]:
    grids = list(_grid_candidates(layout))
    if grids:
        sections = [(xs[0], ys[0], xs[-1], ys[-1]) for xs, ys in grids]
    else:
        sections = [
            (span.bounds[0] - 18, span.bounds[3], span.bounds[0] + 18, layout.height)
            for span in layout.spans
            if _labeled(span, lookup)[0] == "name"
        ]
        if len(sections) > 2:
            # Only one anchored name or two parallel name columns can carry image fields.
            return layout.images[:limit]
    return tuple(
        islice((image for image in layout.images if any(_overlap(section, image) > 0 for section in sections)), limit)
    )


def _overlap(first: Box, second: Box) -> float:
    width = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    height = max(0.0, min(first[3], second[3]) - max(first[1], second[1]))
    return width * height


def grounded_image_spans(
    spans: Iterable[Span], regions: tuple[Box, ...], deterministic: tuple[Span, ...]
) -> tuple[Span, ...]:
    """Keep OCR only when its box is spatially tied to a visible image."""
    seen = []
    for span in spans:
        left, top, right, bottom = span.bounds
        area = (right - left) * (bottom - top)
        if area <= 0 or not any(_overlap(span.bounds, region) >= 0.95 * area for region in regions):
            continue
        if any(_overlap(span.bounds, known.bounds) > 0.05 * area for known in deterministic):
            continue
        seen.append(span)
    return tuple(seen)


def unmatched_image_regions(parsed: ParsedLayout, regions: tuple[Box, ...]) -> tuple[Box, ...]:
    def reviewed_spans() -> Iterator[Span]:
        for record in parsed.records:
            yield from (field.source for field in record.fields)
            for issue in record.issues:
                yield from issue.observations

    reviewed = tuple(span for span in reviewed_spans() if span.method == "ocr")
    return tuple(region for region in regions if not grounded_image_spans(reviewed, (region,), ()))


def parse_mixed_labels(layout: PageLayout, image_lines: tuple[Span, ...], lookup: LabelLookup) -> ParsedLayout | None:
    if not image_lines:
        return None
    labels = [(span, *_labeled(span, lookup)) for span in (*layout.spans, *image_lines)]
    anchors = [span for span, field, _, value in labels if field == "name" and value]
    if len(anchors) != 1 or anchors[0].method != "deterministic":
        return None
    anchor = anchors[0]
    readings: dict[str, list[LocatedField]] = defaultdict(list)
    issues = []
    uncertain = []
    for span, field, label, value in labels:
        if span.method == "deterministic" and span.bounds[1] < anchor.bounds[1] - 2:
            continue
        aligned = abs(span.bounds[0] - anchor.bounds[0]) <= 18 and span.bounds[1] >= anchor.bounds[1] - 2
        if field and value and aligned:
            readings[field].append(LocatedField(field, label, value, span, 1))
        elif span.method == "ocr":
            uncertain.append(span)
        else:
            # Keep the preexisting text parser when surrounding text has its own layout.
            return None
    if uncertain:
        issues.append(_issue("unassigned_pdf_image_text", "Image text has no clearly aligned field label.", uncertain))
    fields = []
    for field, alternatives in readings.items():
        unique = {item.value: item for item in reversed(alternatives)}
        if len(unique) > 1:
            issue_index = len(issues)
            issues.append(
                _issue(
                    "conflicting_pdf_text_and_image",
                    "Compare the differing literal values in the text and image on this page.",
                    (item.source for item in alternatives),
                    field,
                )
            )
            fields.extend(replace(item, review_issue_index=issue_index) for item in unique.values())
        else:
            fields.append(alternatives[0])
    return ParsedLayout("labeled", (LayoutRecord("image_block=1", tuple(fields), tuple(issues)),))


def _parallel_layout(layout: PageLayout, lookup: LabelLookup) -> ParsedLayout | None:
    anchors = sorted(
        (span for span in layout.spans if _labeled(span, lookup)[0] == "name"), key=lambda span: span.bounds[0]
    )
    if len(anchors) < 2:
        return None
    first, last = anchors[0], anchors[-1]
    if last.bounds[0] - first.bounds[0] < max(90, layout.width * 0.22):
        return None
    if len(anchors) != 2 or abs(first.bounds[1] - last.bounds[1]) > 9:
        issue = _issue(
            "ambiguous_pdf_parallel_blocks",
            "The page has no unambiguous pair of side-by-side product anchors.",
            anchors,
        )
        return ParsedLayout("parallel", (LayoutRecord("column_block=1", (), (issue,)),))
    gutter_right = last.bounds[0] - _ALIGN
    gutter_left = gutter_right - 10
    left = []
    right = []
    shared = []
    for span in layout.spans:
        if span.bounds[1] < min(first.bounds[1], last.bounds[1]) - 4:
            continue
        if span.bounds[2] <= gutter_left:
            left.append(span)
        elif span.bounds[0] >= gutter_right:
            right.append(span)
        else:
            shared.append(span)
    records = []
    for index, column in enumerate((left, right), start=1):
        readings: dict[str, list[LocatedField]] = defaultdict(list)
        unmatched = []
        issues = []
        if shared:
            issues.append(_issue("pdf_shared_column_text", "Text crosses the gutter between product blocks.", shared))
        for row in _rows(column):
            span = _combined(row)
            field, label, value = _labeled(span, lookup)
            if field and value:
                readings[field].append(LocatedField(field, label, value, span, index))
            else:
                unmatched.append(span)
        if unmatched:
            issues.append(
                _issue(
                    "pdf_unassigned_block_text", "Text lacks a complete field label in this product block.", unmatched
                )
            )
        fields = []
        for field, options in readings.items():
            if len(options) == 1:
                fields.append(options[0])
            else:
                issues.append(
                    _issue(
                        "pdf_conflicting_block_fields",
                        "This product block contains repeated labels for the same field.",
                        (option.source for option in options),
                        field,
                    )
                )
        if not any(field.field == "name" for field in fields):
            fields = []
            issues.append(_issue("pdf_row_missing_name", "This product block has no unambiguous name.", column, "name"))
        records.append(LayoutRecord(f"column_block={index}", tuple(fields), tuple(issues)))
    return ParsedLayout("parallel", tuple(records))


def parse_layout(layout: PageLayout | None, lookup: LabelLookup, seen_table: bool) -> ParsedLayout | None:
    if layout is None:
        return None
    return _grid_layout(layout, lookup, seen_table) or _parallel_layout(layout, lookup)
