#!/usr/bin/env python3
"""
Convert textbook files into chapter-sized Obsidian Markdown.

PDF and EPUB use different extraction strategies behind the same CLI:
PDFs are reconstructed from bookmark/page layout, while EPUBs are converted
from their native XHTML spine and copied image assets.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import posixpath
import re
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import warnings
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
import xml.etree.ElementTree as ET

import fitz
from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning
from pypdf import PdfReader

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)


ROMAN_NUMERALS = {
    "I": 1,
    "II": 2,
    "III": 3,
    "IV": 4,
    "V": 5,
    "VI": 6,
    "VII": 7,
    "VIII": 8,
    "IX": 9,
    "X": 10,
    "XI": 11,
    "XII": 12,
    "XIII": 13,
    "XIV": 14,
    "XV": 15,
    "XVI": 16,
}

KEEP_HYPHEN_PREFIXES = {
    "anti",
    "cell",
    "double",
    "flu",
    "life",
    "long",
    "non",
    "post",
    "pre",
    "risk",
    "self",
    "short",
    "time",
    "varicella",
}


@dataclass(frozen=True)
class TocRow:
    level: int
    title: str
    page: int


@dataclass(frozen=True)
class Part:
    index: int
    roman: str
    title: str
    printed_page: int
    pdf_page: int


@dataclass
class Chapter:
    global_number: int
    title: str
    start_page: int
    end_page: int
    part_index: int
    chapter_in_part: int
    headings: list[tuple[int, str]] = field(default_factory=list)

    @property
    def stem(self) -> str:
        return f"{self.part_index}-{self.chapter_in_part} {self.title}"


@dataclass
class TextLine:
    page_index: int
    col: int
    y_top: float
    x_min: float
    text: str
    fonts: set[str]
    skip: bool = False


@dataclass
class Figure:
    page_index: int
    col: int
    y_top: float
    caption: str
    fig_no: str | None
    filename: str


@dataclass
class EpubManifestItem:
    item_id: str
    href: str
    media_type: str
    properties: str = ""


@dataclass
class EpubChapter:
    global_number: int
    title: str
    href: str
    hrefs: list[str] = field(default_factory=list)
    part_index: int = 1
    chapter_in_part: int = 1

    @property
    def stem(self) -> str:
        if self.part_index == 1:
            return f"{self.chapter_in_part} {self.title}"
        return f"{self.part_index}-{self.chapter_in_part} {self.title}"


@dataclass
class EpubContext:
    zf: zipfile.ZipFile
    out_dir: Path
    image_subdir: str
    chapter_href: str
    no_images: bool
    copied_images: dict[str, str]
    seen_image_paths: set[Path]


@dataclass(frozen=True)
class EpubTocEntry:
    level: int
    title: str
    href: str


@dataclass(frozen=True)
class TranslationJob:
    job_dir: Path
    chunk_index: int
    source_path: Path
    prompt_path: Path
    target_path: Path


def clean_title(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\x07", " ").replace("\u200b", "")
    text = text.replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_key(text: str) -> str:
    text = clean_title(text).casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def safe_filename(name: str, suffix: str = "") -> str:
    name = clean_title(name)
    name = name.replace(":", " -")
    name = re.sub(r"[\\/]+", "-", name)
    name = re.sub(r'["*?<>|]+', "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "untitled"
    max_len = 150 - len(suffix)
    if len(name) > max_len:
        name = name[:max_len].rstrip(" .")
    return name + suffix


def make_unique(path: Path, seen: set[Path]) -> Path:
    if path not in seen and not path.exists():
        seen.add(path)
        return path
    stem = path.stem
    suffix = path.suffix
    for i in range(2, 10000):
        candidate = path.with_name(f"{stem} {i}{suffix}")
        if candidate not in seen and not candidate.exists():
            seen.add(candidate)
            return candidate
    raise RuntimeError(f"Could not create a unique filename for {path}")


def read_toc(pdf: fitz.Document) -> list[TocRow]:
    rows = []
    for level, title, page in pdf.get_toc(simple=True):
        if not page:
            continue
        rows.append(TocRow(level, clean_title(title), int(page)))
    return rows


def extract_parts(toc: list[TocRow], first_chapter_page: int) -> list[Part]:
    parts: list[Part] = []
    offset = first_chapter_page - 1
    part_pattern = re.compile(r"^([IVXLCDM]+):\s*(.*?),\s*(\d+)$")
    for row in toc:
        match = part_pattern.match(row.title)
        if not match:
            continue
        roman, title, printed = match.groups()
        if roman not in ROMAN_NUMERALS:
            continue
        printed_page = int(printed)
        parts.append(
            Part(
                index=ROMAN_NUMERALS[roman],
                roman=roman,
                title=title.strip(),
                printed_page=printed_page,
                pdf_page=printed_page + offset,
            )
        )
    return sorted(parts, key=lambda p: p.pdf_page)


def part_for_page(parts: list[Part], page: int) -> int:
    current = parts[0].index if parts else 1
    for part in parts:
        if page >= part.pdf_page:
            current = part.index
        else:
            break
    return current


def extract_chapters(toc: list[TocRow], page_count: int) -> list[Chapter]:
    chapter_positions: list[tuple[int, int, str, int]] = []
    for i, row in enumerate(toc):
        if row.level != 1 or not re.fullmatch(r"\d+", row.title):
            continue
        chapter_number = int(row.title)
        child = next((r for r in toc[i + 1 :] if r.level <= 2), None)
        if not child or child.level != 2:
            continue
        match = re.match(rf"^{chapter_number}\s+(.+)$", child.title)
        if not match:
            continue
        chapter_positions.append((i, chapter_number, match.group(1).strip(), child.page))

    if not chapter_positions:
        raise RuntimeError("No numbered chapter bookmarks were found in the PDF.")

    parts = extract_parts(toc, chapter_positions[0][3])
    per_part_counter: dict[int, int] = {}
    chapters: list[Chapter] = []

    for pos, (toc_index, chapter_number, title, start_page) in enumerate(chapter_positions):
        next_start = (
            chapter_positions[pos + 1][3]
            if pos + 1 < len(chapter_positions)
            else page_count + 1
        )
        part_index = part_for_page(parts, start_page)
        per_part_counter[part_index] = per_part_counter.get(part_index, 0) + 1
        next_toc_index = (
            chapter_positions[pos + 1][0]
            if pos + 1 < len(chapter_positions)
            else len(toc)
        )
        headings = [
            (r.level, r.title)
            for r in toc[toc_index + 1 : next_toc_index]
            if r.level >= 3 and r.title
        ]
        chapters.append(
            Chapter(
                global_number=chapter_number,
                title=title,
                start_page=start_page,
                end_page=max(start_page, next_start - 1),
                part_index=part_index,
                chapter_in_part=per_part_counter[part_index],
                headings=headings,
            )
        )
    return chapters


def parse_chapter_filter(value: str | None, chapters: list[Chapter]) -> set[int]:
    if not value:
        return {chapter.global_number for chapter in chapters}
    selected: set[int] = set()
    for piece in value.split(","):
        piece = piece.strip()
        if not piece:
            continue
        if "-" in piece:
            start, end = piece.split("-", 1)
            selected.update(range(int(start), int(end) + 1))
        else:
            selected.add(int(piece))
    available = {chapter.global_number for chapter in chapters}
    unknown = selected - available
    if unknown:
        raise SystemExit(f"Unknown chapter number(s): {', '.join(map(str, sorted(unknown)))}")
    return selected


def collect_page_lines(reader: PdfReader, page_index: int) -> list[TextLine]:
    page = reader.pages[page_index]
    width = float(page.mediabox.width)
    height = float(page.mediabox.height)
    chunks: list[tuple[int, float, float, str, str]] = []

    def visitor(text, cm, tm, font_dict, font_size):  # noqa: ANN001
        text = text.replace("\u00a0", " ")
        text = text.replace("\u00ad", "-")
        text = text.replace("\n", " ")
        if not text.strip():
            return
        x = float(tm[4])
        y = float(tm[5])
        col = 0 if x < width * 0.5 else 1
        font = str((font_dict or {}).get("/BaseFont", ""))
        chunks.append((col, round(y, 1), x, text, font))

    page.extract_text(visitor_text=visitor)

    grouped: dict[tuple[int, float], list[tuple[float, str, str]]] = {}
    for col, y, x, text, font in chunks:
        grouped.setdefault((col, y), []).append((x, text, font))

    lines: list[TextLine] = []
    for (col, y), values in grouped.items():
        values.sort(key=lambda item: item[0])
        text = "".join(item[1] for item in values)
        text = clean_text_line(text)
        if not text:
            continue
        x_min = min(item[0] for item in values)
        fonts = {item[2] for item in values if item[2]}
        y_top = height - y
        lines.append(TextLine(page_index, col, y_top, x_min, text, fonts))
    lines.sort(key=lambda line: (line.col, line.y_top, line.x_min))
    return lines


def clean_text_line(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\u2002", " ").replace("\u2003", " ")
    text = text.replace("\u00a0", " ")
    text = text.replace("\u00ad", "-")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([,.;:)])", r"\1", text)
    text = re.sub(r"([(])\s+", r"\1", text)
    return text.strip()


def is_header_or_noise(line: TextLine, chapter: Chapter) -> bool:
    text = line.text.strip()
    if line.y_top < 55:
        return True
    if re.fullmatch(r"\d{1,4}", text):
        return True
    if text.startswith("SECTION ") or re.match(r"^\d+\s+SECTION\s+", text):
        return True
    if re.match(r"^\d+\s+CHAPTER\s+\d+", text):
        return True
    if text.startswith("ICD-10 CODE"):
        return True
    if line.page_index == chapter.start_page - 1 and line.y_top < 225:
        if normalize_key(text) in {
            normalize_key(chapter.title),
            normalize_key(chapter.title.replace(" of the ", " ")),
        }:
            return True
        title_words = normalize_key(chapter.title).split()
        line_words = normalize_key(text).split()
        if line_words and all(word in title_words for word in line_words):
            return True
    return False


def is_caption_start(text: str) -> bool:
    return bool(re.match(r"^(FIG|Fig\.?)\s*\d+\.\d+", text.replace("\u00a0", " ")))


def caption_fig_no(text: str) -> str | None:
    match = re.search(r"(?:FIG|Fig\.?)\s*(\d+\.\d+)", text.replace("\u00a0", " "))
    return match.group(1) if match else None


def caption_filename_text(caption: str) -> str:
    caption = clean_text_line(caption)
    caption = re.sub(r"^(Fig\.?|FIG)\s*", "FIG ", caption, flags=re.IGNORECASE)
    caption = re.sub(r"\s+", " ", caption)
    match = re.match(r"^(FIG\s+\d+\.\d+)\s+(.*)$", caption, flags=re.IGNORECASE)
    if not match:
        return caption[:120]
    fig, rest = match.groups()
    rest = re.split(r"\.\s+\(", rest, maxsplit=1)[0]
    rest = re.split(r"\s+\(From\s+", rest, maxsplit=1, flags=re.IGNORECASE)[0]
    sentence = re.split(r"(?<=\.)\s+", rest, maxsplit=1)[0]
    return f"{fig.upper()} {sentence}".strip()[:140]


def page_image_blocks(pdf: fitz.Document, page_index: int) -> list[fitz.Rect]:
    blocks = pdf[page_index].get_text("dict")["blocks"]
    return [fitz.Rect(block["bbox"]) for block in blocks if block["type"] == 1]


def expand_image_group(seed: fitz.Rect, candidates: list[fitz.Rect]) -> list[fitz.Rect]:
    group = [seed]
    changed = True
    while changed:
        changed = False
        current = union_rect(group)
        for rect in candidates:
            if rect in group:
                continue
            vertical_gap = min(abs(rect.y1 - current.y0), abs(current.y1 - rect.y0))
            overlaps_y = not (rect.y1 < current.y0 or rect.y0 > current.y1)
            overlaps_x = not (rect.x1 < current.x0 or rect.x0 > current.x1)
            close_stack = vertical_gap <= 14 and not (rect.x1 < current.x0 - 8 or rect.x0 > current.x1 + 8)
            side_by_side = overlaps_y and abs(rect.y0 - current.y0) < 30
            if (close_stack or side_by_side) and (overlaps_x or side_by_side):
                group.append(rect)
                changed = True
                break
    return group


def union_rect(rects: Iterable[fitz.Rect]) -> fitz.Rect:
    iterator = iter(rects)
    result = fitz.Rect(next(iterator))
    for rect in iterator:
        result |= rect
    return result


def collect_figures(
    pdf: fitz.Document,
    reader: PdfReader,
    chapter: Chapter,
    out_dir: Path,
    image_subdir: str,
    zoom: float,
    no_images: bool,
) -> tuple[list[Figure], dict[str, str], dict[tuple[int, int], set[int]], dict[int, set[float]]]:
    figures: list[Figure] = []
    fig_map: dict[str, str] = {}
    skip_caption_lines: dict[tuple[int, int], set[int]] = {}
    skip_caption_y: dict[int, set[float]] = {}
    seen_paths: set[Path] = set()
    image_dir = out_dir / image_subdir if image_subdir else out_dir
    image_dir.mkdir(parents=True, exist_ok=True)

    if no_images:
        return figures, fig_map, skip_caption_lines, skip_caption_y

    for page_index in range(chapter.start_page - 1, chapter.end_page):
        lines = collect_page_lines(reader, page_index)
        image_rects = page_image_blocks(pdf, page_index)
        page_width = pdf[page_index].rect.width

        def rect_col(rect: fitz.Rect) -> int:
            return 0 if rect.x0 < page_width * 0.5 else 1

        used: set[int] = set()
        for col in (0, 1):
            col_lines = [line for line in lines if line.col == col]
            for idx, line in enumerate(col_lines):
                if not is_caption_start(line.text):
                    continue
                caption_parts = [line.text]
                consumed = {idx}
                skip_caption_y.setdefault(page_index, set()).add(round(line.y_top, 1))
                previous_y = line.y_top
                for j in range(idx + 1, min(idx + 8, len(col_lines))):
                    next_line = col_lines[j]
                    if next_line.y_top - previous_y > 17:
                        break
                    if is_caption_start(next_line.text):
                        break
                    caption_parts.append(next_line.text)
                    consumed.add(j)
                    skip_caption_y.setdefault(page_index, set()).add(round(next_line.y_top, 1))
                    previous_y = next_line.y_top
                skip_caption_lines.setdefault((page_index, col), set()).update(consumed)

                caption = clean_text_line(" ".join(caption_parts))
                fig_no = caption_fig_no(caption)
                candidates = [
                    (i, rect)
                    for i, rect in enumerate(image_rects)
                    if i not in used
                    and rect_col(rect) == col
                    and rect.y0 < line.y_top + 8
                    and line.y_top - rect.y1 < 90
                ]
                if not candidates:
                    continue
                seed_i, seed = max(candidates, key=lambda item: item[1].y1)
                group = expand_image_group(
                    seed,
                    [
                        rect
                        for i, rect in enumerate(image_rects)
                        if i not in used and rect_col(rect) == col
                    ],
                )
                for i, rect in enumerate(image_rects):
                    if rect in group:
                        used.add(i)
                crop = union_rect(group)
                crop.x0 = max(0, crop.x0 - 2)
                crop.y0 = max(0, crop.y0 - 2)
                crop.x1 = min(pdf[page_index].rect.width, crop.x1 + 2)
                crop.y1 = min(pdf[page_index].rect.height, crop.y1 + 2)
                filename = safe_filename(caption_filename_text(caption), ".png")
                path = make_unique(image_dir / filename, seen_paths)
                try:
                    pix = pdf[page_index].get_pixmap(
                        matrix=fitz.Matrix(zoom, zoom),
                        clip=crop,
                        alpha=False,
                    )
                    pix.save(path)
                except Exception as exc:  # noqa: BLE001
                    print(f"skipped image on page {page_index + 1}: {exc}")
                    continue
                link_name = f"{image_subdir}/{path.name}" if image_subdir else path.name
                figures.append(Figure(page_index, col, crop.y0, caption, fig_no, link_name))
                if fig_no:
                    fig_map[fig_no] = link_name
        # Save uncaptioned images too, but keep them quiet and position-based.
        for i, rect in enumerate(image_rects):
            if i in used:
                continue
            filename = safe_filename(f"page {page_index + 1} image {i + 1}", ".png")
            path = make_unique(image_dir / filename, seen_paths)
            try:
                pix = pdf[page_index].get_pixmap(
                    matrix=fitz.Matrix(zoom, zoom),
                    clip=rect,
                    alpha=False,
                )
                pix.save(path)
            except Exception as exc:  # noqa: BLE001
                print(f"skipped image on page {page_index + 1}: {exc}")
                continue
            col = 0 if rect.x0 < pdf[page_index].rect.width * 0.5 else 1
            link_name = f"{image_subdir}/{path.name}" if image_subdir else path.name
            figures.append(Figure(page_index, col, rect.y0, "", None, link_name))

    figures.sort(key=lambda fig: (fig.page_index, fig.col, fig.y_top))
    return figures, fig_map, skip_caption_lines, skip_caption_y


def clean_paragraph_lines(lines: list[str]) -> str:
    out = ""
    for raw in lines:
        line = clean_text_line(raw)
        if not line:
            continue
        if not out:
            out = line
            continue
        if out.endswith("-") and line and line[0].islower():
            prefix = re.search(r"([A-Za-z]+)-$", out)
            keep_hyphen = bool(prefix and prefix.group(1).casefold() in KEEP_HYPHEN_PREFIXES)
            if keep_hyphen:
                out += line
            else:
                out = out[:-1] + line
        else:
            out += " " + line
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"\s+([,.;:)])", r"\1", out)
    out = re.sub(r"([(])\s+", r"\1", out)
    return out.strip()


def replace_figure_refs(text: str, fig_map: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        fig_no = match.group(1)
        target = fig_map.get(fig_no)
        if not target:
            return match.group(0)
        return f"[[{target}]]"

    return re.sub(r"(?:Fig\.?|FIG)\s*(\d+\.\d+)", repl, text)


def render_markdown(
    pdf: fitz.Document,
    reader: PdfReader,
    chapter: Chapter,
    out_dir: Path,
    image_subdir: str,
    zoom: float,
    no_images: bool,
    up_title: str | None,
    next_stem: str | None,
) -> str:
    figures, fig_map, skip_caption_lines, skip_caption_y = collect_figures(
        pdf, reader, chapter, out_dir, image_subdir, zoom, no_images
    )
    figure_items = {(fig.page_index, fig.col, round(fig.y_top, 1)): fig for fig in figures}
    heading_by_key = {normalize_key(title): title for _, title in chapter.headings}
    markdown: list[str] = []
    paragraph: list[str] = []
    paragraph_indent: float | None = None
    previous_line: TextLine | None = None
    in_callout = False

    if up_title:
        markdown.append(f"UP : [[{up_title}]]")
    if next_stem:
        markdown.append(f"NEXT : [[{next_stem}]]")
    if markdown:
        markdown.append("")

    def flush_paragraph() -> None:
        nonlocal paragraph, paragraph_indent
        if not paragraph:
            return
        text = replace_figure_refs(clean_paragraph_lines(paragraph), fig_map)
        if text:
            if in_callout:
                markdown.append("> " + text)
            else:
                markdown.append(text)
        paragraph = []
        paragraph_indent = None

    for page_index in range(chapter.start_page - 1, chapter.end_page):
        page_figures = [fig for fig in figures if fig.page_index == page_index]
        lines = collect_page_lines(reader, page_index)
        items: list[tuple[int, float, str, TextLine | Figure]] = []

        for line in lines:
            key = (page_index, line.col)
            col_lines = [candidate for candidate in lines if candidate.col == line.col]
            line_idx = col_lines.index(line)
            if round(line.y_top, 1) in skip_caption_y.get(page_index, set()):
                continue
            if line_idx in skip_caption_lines.get(key, set()):
                continue
            if is_header_or_noise(line, chapter):
                continue
            items.append((line.col, line.y_top, "line", line))

        for fig in page_figures:
            items.append((fig.col, fig.y_top, "figure", fig))

        items.sort(key=lambda item: (item[0], item[1], 0 if item[2] == "figure" else 1))

        for _, _, kind, payload in items:
            if kind == "figure":
                flush_paragraph()
                fig = payload  # type: ignore[assignment]
                markdown.append(f"![[{fig.filename}]]")
                previous_line = None
                continue

            line = payload  # type: ignore[assignment]
            text = line.text
            key = normalize_key(text)
            if key in heading_by_key:
                flush_paragraph()
                in_callout = False
                heading = heading_by_key[key]
                markdown.append("")
                markdown.append(f"# {heading}")
                previous_line = None
                continue
            if key == normalize_key("CLINICAL PEARLS"):
                flush_paragraph()
                in_callout = True
                markdown.append("")
                markdown.append("> [!note] CLINICAL PEARLS")
                previous_line = None
                continue

            starts_new = False
            if paragraph and previous_line:
                if line.page_index != previous_line.page_index or line.col != previous_line.col:
                    starts_new = True
                elif line.y_top - previous_line.y_top > 16:
                    starts_new = True
                elif paragraph_indent is not None and line.x_min > paragraph_indent + 8:
                    starts_new = True
            if starts_new:
                flush_paragraph()
            if paragraph_indent is None:
                paragraph_indent = line.x_min
            paragraph.append(text)
            previous_line = line

    flush_paragraph()
    while len(markdown) > 1 and markdown[-1] == "":
        markdown.pop()
    return "\n".join(markdown) + "\n"


def xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_xml_child(root: ET.Element, local_name: str) -> ET.Element | None:
    for element in root.iter():
        if xml_local_name(element.tag) == local_name:
            return element
    return None


def find_xml_direct_child(root: ET.Element, local_name: str) -> ET.Element | None:
    for element in list(root):
        if xml_local_name(element.tag) == local_name:
            return element
    return None


def find_xml_children(root: ET.Element, local_name: str) -> list[ET.Element]:
    return [element for element in root.iter() if xml_local_name(element.tag) == local_name]


def read_epub_text(zf: zipfile.ZipFile, href: str) -> str:
    return zf.read(href).decode("utf-8", errors="replace")


def epub_zip_path(base_href: str, href: str) -> str:
    parsed = urllib.parse.urlsplit(href)
    if parsed.scheme or href.startswith("data:"):
        return href
    path = urllib.parse.unquote(parsed.path)
    if not path:
        return ""
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(base_href), path))
    return resolved.lstrip("/")


def epub_rootfile_path(zf: zipfile.ZipFile) -> str:
    try:
        container = zf.read("META-INF/container.xml")
    except KeyError as exc:
        raise RuntimeError("This does not look like a valid EPUB: missing META-INF/container.xml.") from exc
    root = ET.fromstring(container)
    rootfile = find_xml_child(root, "rootfile")
    if rootfile is None or not rootfile.attrib.get("full-path"):
        raise RuntimeError("Could not locate the EPUB package document.")
    return rootfile.attrib["full-path"]


def epub_package_data(
    zf: zipfile.ZipFile, opf_path: str
) -> tuple[dict[str, EpubManifestItem], list[str], str | None]:
    root = ET.fromstring(zf.read(opf_path))
    opf_dir = posixpath.dirname(opf_path)
    manifest: dict[str, EpubManifestItem] = {}
    for item in find_xml_children(root, "item"):
        item_id = item.attrib.get("id")
        href = item.attrib.get("href")
        if not item_id or not href:
            continue
        manifest[item_id] = EpubManifestItem(
            item_id=item_id,
            href=posixpath.normpath(posixpath.join(opf_dir, urllib.parse.unquote(href))).lstrip("/"),
            media_type=item.attrib.get("media-type", ""),
            properties=item.attrib.get("properties", ""),
        )

    spine: list[str] = []
    for itemref in find_xml_children(root, "itemref"):
        idref = itemref.attrib.get("idref")
        if idref:
            spine.append(idref)

    title = None
    for element in root.iter():
        if xml_local_name(element.tag) == "title" and element.text:
            title = clean_title(element.text)
            break
    return manifest, spine, title


def epub_toc_labels(
    zf: zipfile.ZipFile, manifest: dict[str, EpubManifestItem]
) -> dict[str, str]:
    labels: dict[str, str] = {}
    nav_item = next(
        (
            item
            for item in manifest.values()
            if "nav" in item.properties.split()
            and item.media_type in {"application/xhtml+xml", "text/html"}
        ),
        None,
    )
    if nav_item:
        soup = BeautifulSoup(read_epub_text(zf, nav_item.href), "lxml")
        toc_nav = None
        for nav in soup.find_all("nav"):
            nav_type = " ".join(
                str(nav.get(attr, ""))
                for attr in ("epub:type", "type", "role", "aria-label")
            ).casefold()
            if "toc" in nav_type or "contents" in nav_type:
                toc_nav = nav
                break
        toc_nav = toc_nav or soup.find("nav") or soup
        for link in toc_nav.find_all("a", href=True):
            href = epub_zip_path(nav_item.href, link["href"])
            if not href or urllib.parse.urlsplit(href).scheme:
                continue
            labels.setdefault(href, clean_title(link.get_text(" ", strip=True)))

    ncx_item = next(
        (item for item in manifest.values() if item.media_type == "application/x-dtbncx+xml"),
        None,
    )
    if ncx_item:
        root = ET.fromstring(zf.read(ncx_item.href))
        for nav_point in find_xml_children(root, "navPoint"):
            content = find_xml_child(nav_point, "content")
            text_node = find_xml_child(nav_point, "text")
            if content is None or text_node is None or not text_node.text:
                continue
            src = content.attrib.get("src", "")
            href = epub_zip_path(ncx_item.href, src)
            if href:
                labels.setdefault(href, clean_title(text_node.text))
    return labels


def epub_toc_entries(
    zf: zipfile.ZipFile, manifest: dict[str, EpubManifestItem]
) -> list[EpubTocEntry]:
    entries: list[EpubTocEntry] = []

    ncx_item = next(
        (item for item in manifest.values() if item.media_type == "application/x-dtbncx+xml"),
        None,
    )
    if ncx_item:
        root = ET.fromstring(zf.read(ncx_item.href))
        nav_map = find_xml_child(root, "navMap")
        if nav_map is not None:
            def walk(parent: ET.Element, level: int) -> None:
                for nav_point in list(parent):
                    if xml_local_name(nav_point.tag) != "navPoint":
                        continue
                    label_node = find_xml_child(nav_point, "text")
                    content = find_xml_child(nav_point, "content")
                    if label_node is not None and label_node.text and content is not None:
                        href = epub_zip_path(ncx_item.href, content.attrib.get("src", ""))
                        href = href.split("#", 1)[0]
                        if href:
                            entries.append(EpubTocEntry(level, clean_title(label_node.text), href))
                    walk(nav_point, level + 1)

            walk(nav_map, 1)
            return entries

    nav_item = next(
        (
            item
            for item in manifest.values()
            if "nav" in item.properties.split()
            and item.media_type in {"application/xhtml+xml", "text/html"}
        ),
        None,
    )
    if nav_item:
        soup = BeautifulSoup(read_epub_text(zf, nav_item.href), "lxml")
        toc_nav = soup.find("nav") or soup

        def walk_list(list_tag: Tag, level: int) -> None:
            for li in list_tag.find_all("li", recursive=False):
                link = li.find("a", href=True, recursive=False)
                if link:
                    href = epub_zip_path(nav_item.href, link["href"]).split("#", 1)[0]
                    if href:
                        entries.append(
                            EpubTocEntry(level, clean_title(link.get_text(" ", strip=True)), href)
                        )
                for child_list in li.find_all(["ol", "ul"], recursive=False):
                    walk_list(child_list, level + 1)

        first_list = toc_nav.find(["ol", "ul"])
        if first_list:
            walk_list(first_list, 1)
    return entries


def epub_htmlish(item: EpubManifestItem) -> bool:
    return item.media_type in {"application/xhtml+xml", "text/html", "application/xml"}


def epub_first_heading(soup: BeautifulSoup) -> str | None:
    for selector in ("h1", "h2", "h3", "title"):
        tag = soup.find(selector)
        if tag:
            text = clean_title(tag.get_text(" ", strip=True))
            if text:
                return text
    return None


def strip_repeated_number(title: str, number: int) -> str:
    title = clean_title(title)
    return re.sub(rf"^{number}\s+(.+)$", r"\1", title).strip()


def discover_epub_chapters(
    zf: zipfile.ZipFile,
    manifest: dict[str, EpubManifestItem],
    spine: list[str],
    toc_labels: dict[str, str],
) -> list[EpubChapter]:
    spine_hrefs = [
        manifest[item_id].href
        for item_id in spine
        if item_id in manifest
        and epub_htmlish(manifest[item_id])
        and "nav" not in manifest[item_id].properties.split()
    ]
    spine_index = {href: i for i, href in enumerate(spine_hrefs)}
    toc_entries = [
        entry
        for entry in epub_toc_entries(zf, manifest)
        if entry.level == 1 and entry.href in spine_index
    ]
    chapter_entries = [
        entry
        for entry in toc_entries
        if re.match(r"^(chapter|ch\.?)\s*\d+\b", entry.title, flags=re.IGNORECASE)
    ]

    if chapter_entries:
        top_boundaries = sorted({spine_index[entry.href] for entry in toc_entries})
        chapters: list[EpubChapter] = []
        for number, entry in enumerate(chapter_entries, start=1):
            start = spine_index[entry.href]
            later_boundaries = [idx for idx in top_boundaries if idx > start]
            end = later_boundaries[0] if later_boundaries else len(spine_hrefs)
            title = re.sub(
                r"^(chapter|ch\.?)\s*\d+\s*[:.\-]?\s*",
                "",
                entry.title,
                flags=re.IGNORECASE,
            ).strip() or entry.title
            chapters.append(
                EpubChapter(
                    global_number=number,
                    title=title,
                    href=entry.href,
                    hrefs=spine_hrefs[start:end],
                    part_index=1,
                    chapter_in_part=number,
                )
            )
        return chapters

    chapters = []
    for item_id in spine:
        item = manifest.get(item_id)
        if not item or not epub_htmlish(item) or "nav" in item.properties.split():
            continue
        try:
            soup = BeautifulSoup(read_epub_text(zf, item.href), "lxml")
        except KeyError:
            continue
        body = soup.find("body") or soup
        has_text = bool(clean_title(body.get_text(" ", strip=True)))
        has_images = bool(body.find("img"))
        if not has_text and not has_images:
            continue
        number = len(chapters) + 1
        title = toc_labels.get(item.href) or epub_first_heading(soup) or f"Chapter {number}"
        title = strip_repeated_number(title, number) or f"Chapter {number}"
        chapters.append(
            EpubChapter(
                global_number=number,
                title=title,
                href=item.href,
                hrefs=[item.href],
                part_index=1,
                chapter_in_part=number,
            )
        )
    if not chapters:
        raise RuntimeError("No readable XHTML spine documents were found in the EPUB.")
    return chapters


def epub_copy_image(src: str, alt: str, ctx: EpubContext) -> str:
    if ctx.no_images:
        return clean_title(alt)
    parsed = urllib.parse.urlsplit(src)
    if parsed.scheme in {"http", "https"}:
        return f"![{clean_title(alt)}]({src})"
    if parsed.scheme == "data" or src.startswith("data:"):
        return clean_title(alt)

    image_href = epub_zip_path(ctx.chapter_href, src)
    if not image_href:
        return clean_title(alt)
    if image_href in ctx.copied_images:
        return f"![[{ctx.copied_images[image_href]}]]"

    try:
        data = ctx.zf.read(image_href)
    except KeyError:
        return clean_title(alt)

    image_dir = ctx.out_dir / ctx.image_subdir if ctx.image_subdir else ctx.out_dir
    image_dir.mkdir(parents=True, exist_ok=True)
    basename = posixpath.basename(image_href)
    stem = Path(basename).stem or "image"
    suffix = Path(basename).suffix
    if not suffix:
        guessed = mimetypes.guess_extension(mimetypes.guess_type(basename)[0] or "")
        suffix = guessed or ".img"
    out_path = make_unique(image_dir / safe_filename(stem, suffix), ctx.seen_image_paths)
    out_path.write_bytes(data)
    link_name = f"{ctx.image_subdir}/{out_path.name}" if ctx.image_subdir else out_path.name
    ctx.copied_images[image_href] = link_name
    return f"![[{link_name}]]"


def epub_inline_to_markdown(node: Any, ctx: EpubContext) -> str:
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag):
        return ""
    name = (node.name or "").lower()
    if name in {"script", "style"}:
        return ""
    if name == "br":
        return "\n"
    if name == "img":
        return epub_copy_image(node.get("src", ""), node.get("alt", ""), ctx)
    content = "".join(epub_inline_to_markdown(child, ctx) for child in node.children)
    content = re.sub(r"[ \t]+", " ", content)
    if name in {"strong", "b"} and content.strip():
        return f"**{content.strip()}**"
    if name in {"em", "i"} and content.strip():
        return f"*{content.strip()}*"
    if name == "sup" and content.strip():
        return f"^{content.strip()}^"
    if name == "sub" and content.strip():
        return f"~{content.strip()}~"
    if name == "a":
        href = node.get("href", "")
        text = content.strip()
        if href.startswith(("http://", "https://")) and text:
            return f"[{text}]({href})"
        return text
    return content


def epub_list_to_markdown(tag: Tag, ctx: EpubContext, depth: int = 0) -> list[str]:
    ordered = tag.name and tag.name.lower() == "ol"
    lines: list[str] = []
    for index, li in enumerate(tag.find_all("li", recursive=False), start=1):
        inline_parts: list[str] = []
        nested: list[str] = []
        for child in li.children:
            if isinstance(child, Tag) and child.name and child.name.lower() in {"ul", "ol"}:
                nested.extend(epub_list_to_markdown(child, ctx, depth + 1))
            elif isinstance(child, Tag) and child.name and child.name.lower() in BLOCK_TAGS:
                block_lines = epub_block_to_markdown(child, ctx)
                inline_parts.append(" ".join(line.strip() for line in block_lines if line.strip()))
            else:
                inline_parts.append(epub_inline_to_markdown(child, ctx))
        text = clean_text_line("".join(inline_parts))
        marker = f"{index}." if ordered else "-"
        if text:
            lines.append(f"{'  ' * depth}{marker} {text}")
        lines.extend(nested)
    return lines


def epub_table_to_markdown(tag: Tag) -> list[str]:
    rows: list[list[str]] = []
    for tr in tag.find_all("tr"):
        cells = [
            clean_text_line(cell.get_text(" ", strip=True)).replace("|", "\\|")
            for cell in tr.find_all(["th", "td"], recursive=False)
        ]
        if cells:
            rows.append(cells)
    if not rows:
        return []
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    lines = ["| " + " | ".join(rows[0]) + " |"]
    lines.append("| " + " | ".join(["---"] * width) + " |")
    for row in rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return lines


BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "body",
    "div",
    "figure",
    "figcaption",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "section",
    "table",
    "ul",
}


def epub_block_to_markdown(node: Any, ctx: EpubContext) -> list[str]:
    if isinstance(node, NavigableString):
        text = clean_text_line(str(node))
        return [text] if text else []
    if not isinstance(node, Tag):
        return []

    name = (node.name or "").lower()
    if name in {"script", "style", "head", "nav"}:
        return []
    if re.fullmatch(r"h[1-6]", name):
        text = clean_text_line(epub_inline_to_markdown(node, ctx))
        return ["", f"{'#' * int(name[1])} {text}"] if text else []
    if name == "p":
        text = clean_text_line(epub_inline_to_markdown(node, ctx))
        return [text] if text else []
    if name == "img":
        image = epub_copy_image(node.get("src", ""), node.get("alt", ""), ctx)
        return [image] if image else []
    if name == "figure":
        lines: list[str] = []
        handled: set[int] = set()
        for child in node.children:
            if isinstance(child, Tag) and child.name and child.name.lower() == "figcaption":
                caption = clean_text_line(epub_inline_to_markdown(child, ctx))
                if caption:
                    lines.append(f"*{caption}*")
            else:
                child_lines = epub_block_to_markdown(child, ctx)
                if child_lines:
                    lines.extend(child_lines)
        return lines
    if name in {"ul", "ol"}:
        return epub_list_to_markdown(node, ctx)
    if name == "table":
        return epub_table_to_markdown(node)
    if name == "blockquote":
        child_lines = []
        for child in node.children:
            child_lines.extend(epub_block_to_markdown(child, ctx))
        return ["> " + line if line else ">" for line in child_lines]
    if name == "hr":
        return ["---"]

    lines: list[str] = []
    for child in node.children:
        lines.extend(epub_block_to_markdown(child, ctx))
    return lines


def compact_markdown(lines: list[str]) -> str:
    compacted: list[str] = []
    blank = 0
    for line in lines:
        line = line.rstrip()
        if not line:
            blank += 1
            if blank <= 1 and compacted:
                compacted.append("")
            continue
        blank = 0
        compacted.append(line)
    while compacted and not compacted[-1]:
        compacted.pop()
    return "\n".join(compacted) + "\n"


def render_epub_markdown(
    zf: zipfile.ZipFile,
    chapter: EpubChapter,
    out_dir: Path,
    image_subdir: str,
    no_images: bool,
    up_title: str | None,
    next_stem: str | None,
    copied_images: dict[str, str],
    seen_image_paths: set[Path],
) -> str:
    lines: list[str] = []
    if up_title:
        lines.append(f"UP : [[{up_title}]]")
    if next_stem:
        lines.append(f"NEXT : [[{next_stem}]]")
    if lines:
        lines.append("")
    for href in chapter.hrefs or [chapter.href]:
        soup = BeautifulSoup(read_epub_text(zf, href), "lxml")
        body = soup.find("body") or soup
        ctx = EpubContext(
            zf=zf,
            out_dir=out_dir,
            image_subdir=image_subdir,
            chapter_href=href,
            no_images=no_images,
            copied_images=copied_images,
            seen_image_paths=seen_image_paths,
        )
        for child in body.children:
            lines.extend(epub_block_to_markdown(child, ctx))
    return compact_markdown(lines)


TRANSLATION_INSTRUCTIONS = (
    "You are a careful Korean medical translator. Translate the Markdown into "
    "natural Korean for clinicians. Preserve Markdown structure, Obsidian wiki "
    "links, image embeds, headings, citations, drug names, dosages, abbreviations, "
    "and figure filenames exactly. Do not add commentary. Return only the translated "
    "Markdown."
)


def translate_markdown_api(markdown: str, model: str, sleep: float = 0.0) -> str:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required for --translation-backend api.")
    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    chunks = split_markdown_for_translation(markdown)
    translated: list[str] = []
    for i, chunk in enumerate(chunks, start=1):
        payload = {
            "model": model,
            "instructions": TRANSLATION_INSTRUCTIONS,
            "input": chunk,
        }
        request = urllib.request.Request(
            f"{base_url}/responses",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"OpenAI API error while translating chunk {i}: {detail}") from exc
        translated.append(extract_response_text(data))
        if sleep:
            time.sleep(sleep)
    return "\n\n".join(part.strip() for part in translated if part.strip()) + "\n"


def translation_prompt(chunk: str) -> str:
    return (
        f"{TRANSLATION_INSTRUCTIONS}\n\n"
        "Translate the following Markdown chunk.\n\n"
        "BEGIN SOURCE MARKDOWN\n"
        f"{chunk}\n"
        "END SOURCE MARKDOWN\n"
    )


def split_markdown_for_translation(markdown: str, max_chars: int = 9000) -> list[str]:
    sections: list[str] = []
    current: list[str] = []
    for line in markdown.splitlines():
        if line.startswith("# ") and current:
            sections.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append("\n".join(current))

    chunks: list[str] = []
    buffer = ""
    for section in sections:
        if len(section) > max_chars:
            if buffer:
                chunks.append(buffer)
                buffer = ""
            paragraphs = section.split("\n\n")
            for paragraph in paragraphs:
                if len(paragraph) > max_chars:
                    chunks.append(paragraph)
                elif not buffer:
                    buffer = paragraph
                elif len(buffer) + len(paragraph) + 2 <= max_chars:
                    buffer += "\n\n" + paragraph
                else:
                    chunks.append(buffer)
                    buffer = paragraph
        elif not buffer:
            buffer = section
        elif len(buffer) + len(section) + 2 <= max_chars:
            buffer += "\n\n" + section
        else:
            chunks.append(buffer)
            buffer = section
    if buffer:
        chunks.append(buffer)
    return chunks


def extract_response_text(data: dict) -> str:
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    parts: list[str] = []
    for item in data.get("output", []):
        for content in item.get("content", []):
            if content.get("type") in {"output_text", "text"} and isinstance(content.get("text"), str):
                parts.append(content["text"])
    if not parts:
        raise RuntimeError("The API response did not contain text output.")
    return "\n".join(parts)


def prepare_translation_jobs(
    markdown: str,
    filename: str,
    out_dir: Path,
    args: argparse.Namespace,
) -> list[TranslationJob]:
    jobs_root = out_dir / args.translation_jobs_dir
    job_dir = jobs_root / safe_filename(Path(filename).stem)
    job_dir.mkdir(parents=True, exist_ok=True)
    chunks = split_markdown_for_translation(markdown, args.translation_chunk_chars)
    jobs: list[TranslationJob] = []
    manifest = {
        "source_markdown": filename,
        "translation_subdir": args.translation_subdir,
        "chunk_count": len(chunks),
        "backend": args.translation_backend,
        "chunks": [],
    }
    for index, chunk in enumerate(chunks, start=1):
        source_path = job_dir / f"{index:03d}.source.md"
        prompt_path = job_dir / f"{index:03d}.prompt.md"
        target_path = job_dir / f"{index:03d}.ko.md"
        source_path.write_text(chunk, encoding="utf-8")
        prompt_path.write_text(translation_prompt(chunk), encoding="utf-8")
        jobs.append(TranslationJob(job_dir, index, source_path, prompt_path, target_path))
        manifest["chunks"].append(
            {
                "index": index,
                "source": source_path.name,
                "prompt": prompt_path.name,
                "target": target_path.name,
            }
        )
    (job_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (job_dir / "README.md").write_text(
        "이 폴더는 API 없이 Codex/Claude Code로 번역하기 위한 작업 단위입니다.\n\n"
        "- `*.source.md`: 원문 chunk\n"
        "- `*.prompt.md`: 그대로 Codex/Claude Code에 넣을 번역 지시문\n"
        "- `*.ko.md`: 번역 결과를 이 이름으로 저장하면 도구가 최종 md로 조립합니다.\n",
        encoding="utf-8",
    )
    return jobs


def assemble_translation_if_complete(
    jobs: list[TranslationJob],
    filename: str,
    out_dir: Path,
    args: argparse.Namespace,
) -> bool:
    if not jobs or not all(job.target_path.exists() for job in jobs):
        return False
    ko_dir = out_dir / args.translation_subdir
    ko_dir.mkdir(parents=True, exist_ok=True)
    ko_path = ko_dir / filename
    if ko_path.exists() and not args.overwrite:
        raise SystemExit(f"{ko_path} exists. Use --overwrite to replace it.")
    parts = [job.target_path.read_text(encoding="utf-8").strip() for job in jobs]
    ko_path.write_text("\n\n".join(part for part in parts if part) + "\n", encoding="utf-8")
    print(f"wrote {ko_path}")
    return True


def run_translation_job(job: TranslationJob, args: argparse.Namespace) -> None:
    if job.target_path.exists() and not args.overwrite:
        print(f"skip existing {job.target_path}")
        return
    prompt = job.prompt_path.read_text(encoding="utf-8")
    backend = args.translation_backend
    if backend == "claude":
        cmd = ["claude", "-p", "--input-format", "text"]
        if args.model:
            cmd.extend(["--model", args.model])
        result = subprocess.run(
            cmd,
            input=prompt,
            text=True,
            capture_output=True,
            timeout=args.translation_timeout,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Claude failed on chunk {job.chunk_index}: {result.stderr.strip()}"
            )
        job.target_path.write_text(result.stdout.strip() + "\n", encoding="utf-8")
        print(f"translated {job.target_path}")
        return
    if backend == "codex":
        cmd = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "--ask-for-approval",
            "never",
            "--sandbox",
            "workspace-write",
            "--output-last-message",
            str(job.target_path),
            "-",
        ]
        if args.model:
            cmd[2:2] = ["--model", args.model]
        result = subprocess.run(
            cmd,
            input=prompt,
            text=True,
            capture_output=True,
            timeout=args.translation_timeout,
            check=False,
            cwd=str(job.job_dir),
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Codex failed on chunk {job.chunk_index}: {result.stderr.strip() or result.stdout.strip()}"
            )
        print(f"translated {job.target_path}")
        return
    raise RuntimeError(f"Unsupported command translation backend: {backend}")


def write_translated_copy(
    markdown: str,
    filename: str,
    out_dir: Path,
    args: argparse.Namespace,
) -> None:
    if args.translate != "ko":
        return
    if args.translation_backend == "api":
        ko_dir = out_dir / args.translation_subdir
        ko_dir.mkdir(parents=True, exist_ok=True)
        model = args.model or "gpt-5.5"
        ko_markdown = translate_markdown_api(markdown, model, args.api_sleep)
        ko_path = ko_dir / filename
        if ko_path.exists() and not args.overwrite:
            raise SystemExit(f"{ko_path} exists. Use --overwrite to replace it.")
        ko_path.write_text(ko_markdown, encoding="utf-8")
        print(f"wrote {ko_path}")
        return

    jobs = prepare_translation_jobs(markdown, filename, out_dir, args)
    if args.translation_backend == "jobs":
        if not assemble_translation_if_complete(jobs, filename, out_dir, args):
            print(f"prepared {len(jobs)} translation job(s) in {jobs[0].job_dir}")
        return

    if args.translation_backend in {"codex", "claude"}:
        for job in jobs:
            run_translation_job(job, args)
        assemble_translation_if_complete(jobs, filename, out_dir, args)
        return

    raise RuntimeError(f"Unknown translation backend: {args.translation_backend}")


def write_pdf_chapters(args: argparse.Namespace, book_path: Path, out_dir: Path) -> None:
    pdf = fitz.open(book_path)
    reader = PdfReader(str(book_path))
    toc = read_toc(pdf)
    chapters = extract_chapters(toc, pdf.page_count)

    if args.list_chapters:
        for chapter in chapters:
            print(
                f"{chapter.global_number:>3}  "
                f"{chapter.part_index}-{chapter.chapter_in_part:<3}  "
                f"pp. {chapter.start_page}-{chapter.end_page}  "
                f"{chapter.title}"
            )
        return

    selected = parse_chapter_filter(args.chapters, chapters)
    selected_chapters = [chapter for chapter in chapters if chapter.global_number in selected]
    stem_by_global = {
        chapter.global_number: safe_filename(chapter.stem)
        for chapter in chapters
    }

    for chapter in selected_chapters:
        next_chapter = next(
            (candidate for candidate in chapters if candidate.global_number == chapter.global_number + 1),
            None,
        )
        next_stem = stem_by_global[next_chapter.global_number] if next_chapter else None
        up_title = None if args.up_title == "auto" else args.up_title
        markdown = render_markdown(
            pdf=pdf,
            reader=reader,
            chapter=chapter,
            out_dir=out_dir,
            image_subdir=args.image_subdir.strip("/"),
            zoom=args.image_zoom,
            no_images=args.no_images,
            up_title=up_title,
            next_stem=next_stem,
        )
        filename = safe_filename(chapter.stem, ".md")
        out_path = out_dir / filename
        if out_path.exists() and not args.overwrite:
            raise SystemExit(f"{out_path} exists. Use --overwrite to replace it.")
        out_path.write_text(markdown, encoding="utf-8")
        print(f"wrote {out_path}")
        write_translated_copy(markdown, filename, out_dir, args)


def write_epub_chapters(args: argparse.Namespace, book_path: Path, out_dir: Path) -> None:
    with zipfile.ZipFile(book_path) as zf:
        opf_path = epub_rootfile_path(zf)
        manifest, spine, book_title = epub_package_data(zf, opf_path)
        toc_labels = epub_toc_labels(zf, manifest)
        chapters = discover_epub_chapters(zf, manifest, spine, toc_labels)

        if args.list_chapters:
            for chapter in chapters:
                print(
                    f"{chapter.global_number:>3}  "
                    f"{chapter.part_index}-{chapter.chapter_in_part:<3}  "
                    f"epub  {chapter.title}"
                )
            return

        selected = parse_chapter_filter(args.chapters, chapters)  # type: ignore[arg-type]
        selected_chapters = [
            chapter for chapter in chapters if chapter.global_number in selected
        ]
        stem_by_global = {
            chapter.global_number: safe_filename(chapter.stem)
            for chapter in chapters
        }
        copied_images: dict[str, str] = {}
        seen_image_paths: set[Path] = set()
        up_title = book_title if args.up_title == "auto" else args.up_title

        for chapter in selected_chapters:
            next_chapter = next(
                (
                    candidate
                    for candidate in chapters
                    if candidate.global_number == chapter.global_number + 1
                ),
                None,
            )
            next_stem = stem_by_global[next_chapter.global_number] if next_chapter else None
            markdown = render_epub_markdown(
                zf=zf,
                chapter=chapter,
                out_dir=out_dir,
                image_subdir=args.image_subdir.strip("/"),
                no_images=args.no_images,
                up_title=up_title,
                next_stem=next_stem,
                copied_images=copied_images,
                seen_image_paths=seen_image_paths,
            )
            filename = safe_filename(chapter.stem, ".md")
            out_path = out_dir / filename
            if out_path.exists() and not args.overwrite:
                raise SystemExit(f"{out_path} exists. Use --overwrite to replace it.")
            out_path.write_text(markdown, encoding="utf-8")
            print(f"wrote {out_path}")
            write_translated_copy(markdown, filename, out_dir, args)


def write_chapters(args: argparse.Namespace) -> None:
    book_path = Path(args.book).expanduser()
    out_dir = Path(args.out).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    suffix = book_path.suffix.casefold()
    if suffix == ".pdf":
        write_pdf_chapters(args, book_path, out_dir)
    elif suffix == ".epub":
        write_epub_chapters(args, book_path, out_dir)
    else:
        raise SystemExit(
            f"Unsupported input format '{suffix or 'unknown'}'. "
            "Supported now: .pdf, .epub."
        )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Split PDF or EPUB textbooks into Obsidian Markdown chapters."
    )
    parser.add_argument("book", help="Path to the source .pdf or .epub file.")
    parser.add_argument("--out", default="obsidian_export", help="Output directory.")
    parser.add_argument(
        "--chapters",
        help="Global chapter numbers to export, e.g. 1 or 1-6 or 1,3,8-10. Defaults to all.",
    )
    parser.add_argument("--list-chapters", action="store_true", help="Print detected chapters.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing files.")
    parser.add_argument(
        "--image-subdir",
        default="images",
        help="Subdirectory for images inside --out. Use '' to place images next to notes.",
    )
    parser.add_argument(
        "--image-zoom",
        type=float,
        default=2.0,
        help="Rendered PDF figure crop scale. EPUB images are copied at original size.",
    )
    parser.add_argument("--no-images", action="store_true", help="Do not export image assets.")
    parser.add_argument(
        "--up-title",
        default="auto",
        help="Obsidian wiki target for the UP line. 'auto' uses EPUB metadata and omits PDF UP. Use '' to omit.",
    )
    parser.add_argument(
        "--translate",
        choices=["none", "ko"],
        default="none",
        help="Optionally prepare or run Korean translation for generated Markdown.",
    )
    parser.add_argument(
        "--translation-backend",
        choices=["jobs", "codex", "claude", "api"],
        default="jobs",
        help="Translation runner. 'jobs' only writes chunk prompts; 'codex' and 'claude' use local CLIs; 'api' uses OPENAI_API_KEY.",
    )
    parser.add_argument(
        "--translation-subdir",
        default="ko",
        help="Subdirectory for translated Markdown files.",
    )
    parser.add_argument(
        "--translation-jobs-dir",
        default="_translation_jobs",
        help="Subdirectory for source chunks, prompts, and intermediate translated chunks.",
    )
    parser.add_argument(
        "--translation-chunk-chars",
        type=int,
        default=7000,
        help="Approximate maximum characters per translation chunk.",
    )
    parser.add_argument(
        "--translation-timeout",
        type=int,
        default=1800,
        help="Timeout in seconds for each local Codex/Claude translation chunk.",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("TRANSLATION_MODEL"),
        help="Optional model passed to the selected translation backend.",
    )
    parser.add_argument(
        "--api-sleep",
        type=float,
        default=0.0,
        help="Seconds to sleep between API translation calls.",
    )
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    if args.up_title == "":
        args.up_title = None
    try:
        write_chapters(args)
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
