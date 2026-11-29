# -*- coding: utf-8 -*-
"""
parse_courseware.py - Economics Courseware & Problem Set Ingestion Tool
Extracts clean text and mathematical formulas from lecture slides (.pptx, .pdf),
Word documents (.docx), subtitle files (.srt, .vtt), and text notes to prepare
structured context for the AI tutor.
"""

import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def extract_docx_text(file_path):
    """Extract paragraphs and headings from Word documents (.docx)."""
    try:
        with zipfile.ZipFile(file_path, 'r') as docx_zip:
            xml_content = docx_zip.read('word/document.xml')
            tree = ET.fromstring(xml_content)
            ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
            
            paragraphs = []
            for p in tree.iterfind('.//w:p', ns):
                texts = [node.text for node in p.iterfind('.//w:t', ns) if node.text]
                full_text = "".join(texts).strip()
                if full_text:
                    paragraphs.append(full_text)
            return "\n\n".join(paragraphs)
    except Exception as e:
        return f"[Error parsing .docx: {e}]"


def extract_pptx_text(file_path):
    """Extract slide-by-slide text from PowerPoint presentations (.pptx)."""
    try:
        from pptx import Presentation
        prs = Presentation(file_path)
        slides_text = []
        for idx, slide in enumerate(prs.slides, start=1):
            slide_content = [f"=== [Slide {idx}] ==="]
            for shape in slide.shapes:
                if shape.has_text_frame:
                    for paragraph in shape.text_frame.paragraphs:
                        text = paragraph.text.strip()
                        if text:
                            slide_content.append(f"- {text}")
                elif shape.has_table:
                    slide_content.append("[Table Data]")
                    for row in shape.table.rows:
                        row_vals = [cell.text.strip() for cell in row.cells]
                        slide_content.append(" | ".join(row_vals))
            slides_text.append("\n".join(slide_content))
        return "\n\n".join(slides_text)
    except Exception as e:
        return f"[Error parsing .pptx: {e}]"


def extract_pdf_text(file_path):
    """Extract page-by-page text from PDF documents (.pdf) using PyMuPDF."""
    try:
        import fitz

        pages_text = []
        with fitz.open(file_path) as doc:
            for idx, page in enumerate(doc, start=1):
                text = page.get_text("text").strip()
                if text:
                    pages_text.append(f"=== [Page {idx}] ===\n{text}")
        return "\n\n".join(pages_text)
    except Exception as e:
        return f"[Error parsing .pdf: {e}]"


def _format_sub_ts(raw_ts: str) -> str:
    """Normalize SRT/VTT timestamp ('00:12:34,567' or '12:34.567') to '[MM:SS]' or '[HH:MM:SS]'."""
    clean = raw_ts.strip().replace(",", ".").split(".")[0]
    parts = clean.split(":")
    if len(parts) == 3:
        h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
        return f"[{h:02d}:{m:02d}:{s:02d}]" if h > 0 else f"[{m:02d}:{s:02d}]"
    if len(parts) == 2:
        m, s = int(parts[0]), int(parts[1])
        return f"[{m:02d}:{s:02d}]"
    return f"[{clean}]"


def extract_subtitle_text(file_path):
    """Extract timestamped text from .srt or .vtt subtitle files."""
    try:
        try:
            content = Path(file_path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            content = Path(file_path).read_text(encoding="utf-8-sig", errors="replace")

        if content.startswith("\ufeff"):
            content = content[1:]

        lines = content.splitlines()
        entries = []
        current_ts = None
        buf = []
        ts_re = re.compile(r"^(\d{1,2}:)?\d{1,2}:\d{2}[,.]\d{3}\s*-->\s*")

        for raw in lines:
            line = raw.strip()
            if not line:
                if current_ts and buf:
                    entries.append(f"{current_ts} {' '.join(buf)}")
                current_ts = None
                buf = []
                continue
            if line.upper().startswith("WEBVTT") or line.startswith(("NOTE ", "STYLE", "REGION")):
                continue
            if line.isdigit() and current_ts is None:
                continue
            if ts_re.match(line):
                if current_ts and buf:
                    entries.append(f"{current_ts} {' '.join(buf)}")
                start_part = line.split("-->")[0].strip()
                current_ts = _format_sub_ts(start_part)
                buf = []
                continue
            cleaned = re.sub(r"<[^>]+>", "", line).strip()
            if cleaned:
                buf.append(cleaned)

        if current_ts and buf:
            entries.append(f"{current_ts} {' '.join(buf)}")
        return "\n".join(entries)
    except Exception as e:
        return f"[Error parsing subtitle: {e}]"


def parse_courseware(file_path):
    p = Path(file_path)
    if not p.exists():
        print(f"[Error] File not found: {file_path}", file=sys.stderr)
        return ""

    ext = p.suffix.lower()
    if ext == ".docx":
        return extract_docx_text(str(p))
    elif ext == ".pptx":
        return extract_pptx_text(str(p))
    elif ext == ".pdf":
        return extract_pdf_text(str(p))
    elif ext in [".srt", ".vtt"]:
        return extract_subtitle_text(str(p))
    elif ext in [".txt", ".md"]:
        with open(p, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    else:
        # Fallback for other text formats
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
        except Exception as e:
            return f"[Unsupported format or binary file: {ext}]"


def main():
    if len(sys.argv) < 2:
        print("Usage: python parse_courseware.py <path_to_courseware_file>")
        sys.exit(1)
        
    file_path = sys.argv[1]
    result = parse_courseware(file_path)
    print(result)


if __name__ == "__main__":
    main()
