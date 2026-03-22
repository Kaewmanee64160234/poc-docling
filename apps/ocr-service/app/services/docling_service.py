"""DoclingService — PDF / DOCX extraction pipeline.

Extraction tier order for PDF text files:
  1. Docling full model   — layout AI (DocLayNet) + TableFormer  [GPU optional]
  2. docling-parse C++    — correct Thai ToUnicode CMap, word+bbox level  ★
  3. PyMuPDF              — last-resort fallback

For scanned PDFs, OcrPipeline (EasyOCR) is called upstream before this service.
"""
from __future__ import annotations

import base64
import logging
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import fitz  # PyMuPDF — tier-3 fallback only

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Thai span-joining helper  (used by PyMuPDF fallback)
# ─────────────────────────────────────────────────────────────────────────────

def _join_thai_spans(parts: list[str]) -> str:
    """Join PDF text spans without spurious spaces around Thai combining marks.

    PyMuPDF sometimes places a vowel / tone mark in its own span separated
    from the base consonant by a space.  This helper skips that space when
    the *next* span starts with such a mark (or the current span ends with
    one), so downstream normalisation sees the correct codepoint sequence.
    """
    COMBINING_START = set("ิีึืุูั็่้๊๋์ํฺ๎า")
    non_empty = [p for p in parts if p]
    result: list[str] = []
    for i, part in enumerate(non_empty):
        result.append(part)
        if i < len(non_empty) - 1:
            nxt = non_empty[i + 1]
            if nxt[0] in COMBINING_START:
                continue
            if part[-1] in COMBINING_START:
                continue
            if part.strip() == "":
                continue
        result.append(" ")
    return "".join(result).strip()


# ─────────────────────────────────────────────────────────────────────────────
# Image utilities
# ─────────────────────────────────────────────────────────────────────────────

_EXT_MIME: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "jfif": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
    "tif": "image/tiff",
    "jpx": "image/jp2",
}
_INLINE_MAX_BYTES = 2 * 1024 * 1024  # 2 MB — larger images saved to disk only


def _bytes_to_data_uri(data: bytes, ext: str) -> str | None:
    if len(data) > _INLINE_MAX_BYTES:
        return None
    safe = ext.lstrip(".").lower()
    if safe in {"jpg", "jfif"}:
        safe = "jpeg"
    mime = _EXT_MIME.get(safe, "image/png")
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def escape_html(value: str) -> str:
    return (
        value.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
             .replace('"', "&quot;")
             .replace("'", "&#39;")
    )


# ─────────────────────────────────────────────────────────────────────────────
# DoclingService
# ─────────────────────────────────────────────────────────────────────────────

class DoclingService:
    WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    NAMESPACES = {"w": WORD_NS}

    def __init__(self, data_root: Path | None = None) -> None:
        self._data_root = data_root
        self._converter = None      # Docling full model (tier 1)
        self._dp_parser = None      # docling-parse C++ parser (tier 2)
        self._init_docling_converter()
        self._init_docling_parse()

    # ── initialisation ────────────────────────────────────────────────────────

    def _init_docling_converter(self) -> None:
        """Initialise Docling DocumentConverter (tier 1 — layout AI + GPU)."""
        try:
            from docling.document_converter import DocumentConverter, PdfFormatOption  # type: ignore
            from docling.datamodel.base_models import InputFormat  # type: ignore
            from docling.datamodel.pipeline_options import (  # type: ignore
                PdfPipelineOptions,
                EasyOcrOptions,
                AcceleratorOptions,
                AcceleratorDevice,
                TableStructureOptions,
            )
            from app.core.config import get_settings

            settings = get_settings()
            gpu = settings.gpu_enabled

            ocr_options = EasyOcrOptions(
                lang=["th", "en"],
                use_gpu=gpu,
                confidence_threshold=0.5,
                model_storage_directory=settings.easyocr_model_dir,
                force_full_page_ocr=False,
            )
            accelerator_options = AcceleratorOptions(
                num_threads=settings.num_threads,
                device=AcceleratorDevice.CUDA if gpu else AcceleratorDevice.CPU,
            )
            pipeline_options = PdfPipelineOptions(
                do_ocr=True,
                do_table_structure=True,
                ocr_options=ocr_options,
                accelerator_options=accelerator_options,
                table_structure_options=TableStructureOptions(do_cell_matching=True),
            )
            self._converter = DocumentConverter(
                format_options={
                    InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
                }
            )
            logger.info(
                "Docling full model ready (gpu=%s, device=%s)",
                gpu, "CUDA" if gpu else "CPU",
            )
        except ImportError as exc:
            logger.warning("Docling not available (%s) — tier-1 disabled", exc)
        except Exception as exc:
            logger.warning("Docling init failed (%s) — tier-1 disabled", exc)

    def _init_docling_parse(self) -> None:
        """Initialise docling-parse C++ parser (tier 2).

        docling-parse คือ C++ PDF text parser ที่ Docling ใช้ภายในอยู่แล้ว
        ข้อดีหลักเทียบกับ PyMuPDF:
          - parse Thai ToUnicode CMap ได้ถูกต้อง → ไม่มี "ส านัก"
          - ให้ output ระดับ char/word/line พร้อม bbox พิกัดจริง
          - เขียนด้วย C++ จึงเร็วกว่า Python-based parser
        """
        try:
            from docling_parse.pdf_parser import DoclingPdfParser  # type: ignore
            self._dp_parser = DoclingPdfParser()
            logger.info("docling-parse C++ parser ready (tier-2)")
        except ImportError:
            logger.warning(
                "docling-parse not installed — tier-2 disabled. "
                "Install with: pip install docling-parse>=3.0.0"
            )
        except Exception as exc:
            logger.warning("docling-parse init failed (%s) — tier-2 disabled", exc)

    # ── image storage ─────────────────────────────────────────────────────────

    def _image_dir(self, document_id: str) -> Path:
        root = self._data_root or Path("/tmp")
        path = root / "images" / document_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _save_image(self, data: bytes, ext: str, document_id: str, name: str) -> Path:
        safe = ext.lstrip(".").lower()
        if safe in {"jpg", "jfif"}:
            safe = "jpeg"
        out = self._image_dir(document_id) / f"{name}.{safe}"
        out.write_bytes(data)
        return out

    # ── public API ────────────────────────────────────────────────────────────

    def extract(
        self, file_path: Path, source_type: str, document_id: str = "doc"
    ) -> list[dict]:
        if source_type == "docx":
            blocks = self._extract_docx_blocks(file_path, document_id)
            return [{"page_no": 1, "image_path": None, "blocks": blocks}]

        if source_type == "pdf_text":
            pages_data = self._extract_pdf_blocks(file_path, document_id)
            return [
                {"page_no": page_no, "image_path": None, "blocks": blocks}
                for page_no, blocks in pages_data
            ]

        return []

    # ═════════════════════════════════════════════════════════════════════════
    # PDF extraction — 3-tier fallback chain
    # ═════════════════════════════════════════════════════════════════════════

    def _extract_pdf_blocks(
        self, file_path: Path, document_id: str
    ) -> list[tuple[int, list[dict]]]:
        """Extract PDF with 3-tier fallback.

        Tier 1: Docling full model  — best layout quality, GPU optional
        Tier 2: docling-parse C++  — correct Thai text, word-level bbox  ★
        Tier 3: PyMuPDF            — last resort (Thai CMap may be wrong)
        """

        # ── Tier 1: Docling full model ────────────────────────────────────────
        if self._converter is not None:
            try:
                result = self._converter.convert(str(file_path))
                pages = self._map_docling_result(result, document_id)
                if pages:
                    logger.info("[tier-1] Docling full model OK: %s", document_id)
                    return pages
                logger.warning("[tier-1] Docling returned empty — trying tier-2")
            except Exception as exc:
                logger.warning("[tier-1] Docling failed (%s) — trying tier-2", exc)

        # ── Tier 2: docling-parse C++ ─────────────────────────────────────────
        if self._dp_parser is not None:
            try:
                pages = self._extract_with_docling_parse(file_path, document_id)
                if pages:
                    logger.info("[tier-2] docling-parse OK: %s", document_id)
                    return pages
                logger.warning("[tier-2] docling-parse returned empty — trying tier-3")
            except Exception as exc:
                logger.warning("[tier-2] docling-parse failed (%s) — trying tier-3", exc)

        # ── Tier 3: PyMuPDF ───────────────────────────────────────────────────
        logger.info("[tier-3] Using PyMuPDF fallback: %s", document_id)
        return self._extract_with_pymupdf(file_path, document_id)

    # ═════════════════════════════════════════════════════════════════════════
    # Tier 2 — docling-parse C++ implementation
    # ═════════════════════════════════════════════════════════════════════════

    def _extract_with_docling_parse(
        self, file_path: Path, document_id: str
    ) -> list[tuple[int, list[dict]]]:
        """Extract PDF using docling-parse (C++ backend).

        docling-parse.PdfDocument.iterate_pages() yields PredictedPage objects.
        Each page exposes iterate_cells(unit_type=TextCellUnit.WORD) which gives
        word-level cells with:
          - cell.text  : decoded text (Thai CMap handled by C++ parser)
          - cell.rect  : bounding box (.l .t .r .b in page-coordinate space)

        We group words into lines (by y-coordinate proximity) and then lines
        into paragraph blocks (by vertical gap).  Thai text has no word-space
        characters at line boundaries so words are concatenated directly.
        """
        from docling_parse.pdf_parser import DoclingPdfParser, PdfDocument  # type: ignore
        from docling_core.types.doc.page import TextCellUnit  # type: ignore

        parser = DoclingPdfParser()
        pdf_doc: PdfDocument = parser.load(path_or_stream=str(file_path))

        pages: list[tuple[int, list[dict]]] = []

        for page_no, pred_page in pdf_doc.iterate_pages():
            blocks = self._map_dp_page(pred_page, page_no, document_id)
            pages.append((page_no, blocks))

        return pages

    def _map_dp_page(
        self, pred_page, page_no: int, document_id: str
    ) -> list[dict]:
        """Convert a single docling-parse PredictedPage into our block list."""
        from docling_core.types.doc.page import TextCellUnit  # type: ignore

        # ── Page geometry ─────────────────────────────────────────────────────
        page_w = float(pred_page.size.width)
        page_h = float(pred_page.size.height)   # noqa: F841 — kept for reference
        page_center = page_w / 2.0
        left_margin = page_w * 0.08             # ~8% from left edge = body margin

        # ── Step 1: collect all word cells sorted by position ─────────────────
        # TextCellUnit.WORD ให้ word-level แต่ละ word มี .rect และ .text
        # เรียงตาม (top, left) เพื่อให้ได้ reading order
        all_words = sorted(
            pred_page.iterate_cells(unit_type=TextCellUnit.WORD),
            key=lambda w: (float(w.rect.t), float(w.rect.l)),
        )

        if not all_words:
            logger.debug("[dp] page %d — no words found", page_no)
            return []

        # ── Step 2: group words into visual lines ──────────────────────────────
        # คำที่มี y_top ใกล้กัน (< LINE_Y_THRESHOLD px) ถือว่าอยู่ line เดียวกัน
        LINE_Y_THRESHOLD = 4.0      # pixels — ปรับได้ถ้า font size ใหญ่มาก

        raw_lines: list[list] = []  # list of word lists
        current_line: list = []
        last_y: float | None = None

        for word in all_words:
            y = float(word.rect.t)
            if last_y is None or abs(y - last_y) > LINE_Y_THRESHOLD:
                if current_line:
                    raw_lines.append(current_line)
                current_line = []
                last_y = y
            current_line.append(word)

        if current_line:
            raw_lines.append(current_line)

        # ── Step 3: group lines into paragraph blocks ──────────────────────────
        # บรรทัดที่อยู่ใกล้กันในแนวตั้ง (< PARA_GAP px) ถือว่าเป็น paragraph เดียวกัน
        # ค่า PARA_GAP ควรประมาณ 1.2–1.5× line height
        PARA_GAP = 14.0             # pixels — ปรับตาม font size ของเอกสาร

        para_groups: list[list[list]] = []  # list of (list of lines)

        for line in raw_lines:
            line_top = float(min(w.rect.t for w in line))
            if para_groups:
                # คำนวณ bottom ของบรรทัดสุดท้ายใน paragraph ก่อนหน้า
                prev_para_last_line = para_groups[-1][-1]
                prev_bottom = float(max(w.rect.b for w in prev_para_last_line))
                gap = line_top - prev_bottom
                if gap < PARA_GAP:
                    para_groups[-1].append(line)
                    continue
            para_groups.append([line])

        # ── Step 4: สร้าง block dict สำหรับแต่ละ paragraph ───────────────────
        blocks: list[dict] = []

        for order, para_lines in enumerate(para_groups, start=1):
            # รวมคำทั้งหมดใน paragraph
            all_para_words = [w for line in para_lines for w in line]

            # ── ต่อ text: ภาษาไทยไม่ใส่ space ระหว่างบรรทัด ────────────────
            # แต่ต้องใส่ space ระหว่าง word ที่เป็น latin/number ─────────────
            text_parts: list[str] = []
            for line in para_lines:
                for word in sorted(line, key=lambda w: float(w.rect.l)):
                    text_parts.append(word.text)
            text = "".join(text_parts)

            if not text.strip():
                continue

            # ── bbox ของทั้ง paragraph ────────────────────────────────────────
            bx0 = float(min(w.rect.l for w in all_para_words))
            by0 = float(min(w.rect.t for w in all_para_words))
            bx1 = float(max(w.rect.r for w in all_para_words))
            by1 = float(max(w.rect.b for w in all_para_words))

            # ── alignment detection ───────────────────────────────────────────
            block_center  = (bx0 + bx1) / 2.0
            is_centered   = abs(block_center - page_center) < page_w * 0.10
            alignment     = "center" if is_centered else None

            # ── indent detection (relative to body margin) ────────────────────
            indent_pt     = bx0 - left_margin
            indent_left   = int(indent_pt * 20) if indent_pt > 2 else None  # twips

            # ── classify block type ───────────────────────────────────────────
            block_type = self._classify_pdf_block(text, is_centered)

            layout = {
                "bbox":              [bx0, by0, bx1, by1],
                "reading_order":     order,
                "alignment":         alignment,
                "indent_left":       indent_left,
                "indent_first_line": None,
                "indent_hanging":    None,
                "tabs":              [],
            }

            blocks.append({
                "block_id":      f"{page_no}-{order}",
                "type":          block_type,
                "reading_order": order,
                "raw_text":      text,
                "bbox":          [bx0, by0, bx1, by1],
                "confidence":    0.99,
                "flags":         ["docling_parse"],   # tag เพื่อ tracing
                "meta":          {"layout": layout},
            })

        logger.debug("[dp] page %d → %d blocks", page_no, len(blocks))
        return blocks

    # ═════════════════════════════════════════════════════════════════════════
    # Tier 1 — Docling full model result mapper
    # ═════════════════════════════════════════════════════════════════════════

    def _map_docling_result(
        self, result, document_id: str
    ) -> list[tuple[int, list[dict]]]:
        """Convert a Docling ConversionResult to our internal page/block format."""
        try:
            from docling_core.types.doc import DocItemLabel  # type: ignore
        except ImportError:
            DocItemLabel = None

        pages: list[tuple[int, list[dict]]] = []
        doc = result.document

        # group items by page number
        page_map: dict[int, list] = {}
        for item, _ in doc.iterate_items():
            prov = getattr(item, "prov", None)
            page_no = prov[0].page_no if prov else 1
            page_map.setdefault(page_no, []).append(item)

        for page_no in sorted(page_map):
            blocks: list[dict] = []
            for order, item in enumerate(page_map[page_no], start=1):
                block = self._docling_item_to_block(
                    item, page_no, order, document_id, DocItemLabel
                )
                if block:
                    blocks.append(block)
            pages.append((page_no, blocks))

        return pages

    def _docling_item_to_block(
        self, item, page_no: int, order: int, document_id: str, DocItemLabel
    ) -> dict | None:
        prov = getattr(item, "prov", None)
        bbox = None
        if prov:
            b = prov[0].bbox
            bbox = [float(b.l), float(b.t), float(b.r), float(b.b)]

        label = getattr(item, "label", None)

        # table
        if hasattr(item, "data") and hasattr(item.data, "grid"):
            return self._docling_table_to_block(item, page_no, order, bbox)

        # image
        if hasattr(item, "image") and item.image:
            return self._docling_image_to_block(item, page_no, order, document_id, bbox)

        # text
        text = getattr(item, "text", None) or ""
        if not text.strip():
            return None

        block_type = self._map_docling_label(label, text, DocItemLabel)
        is_centered = block_type == "title"
        indent_pt = bbox[0] - 50.0 if bbox else 0
        indent_left = int(indent_pt * 20) if indent_pt > 2 else None

        return {
            "block_id":      f"{page_no}-{order}",
            "type":          block_type,
            "reading_order": order,
            "raw_text":      text,
            "bbox":          bbox,
            "confidence":    0.99,
            "flags":         ["docling"],
            "meta": {
                "layout": {
                    "bbox":              bbox,
                    "reading_order":     order,
                    "alignment":         "center" if is_centered else None,
                    "indent_left":       indent_left,
                    "indent_first_line": None,
                    "indent_hanging":    None,
                    "tabs":              [],
                }
            },
        }

    @staticmethod
    def _map_docling_label(label, text: str, DocItemLabel) -> str:
        if DocItemLabel is None:
            return "paragraph"
        label_map = {
            DocItemLabel.TITLE:          "title",
            DocItemLabel.SECTION_HEADER: "section_header",
            DocItemLabel.LIST_ITEM:      "list_item",
            DocItemLabel.TABLE:          "table",
            DocItemLabel.CAPTION:        "figure_caption",
            DocItemLabel.FOOTNOTE:       "footnote",
        }
        mapped = label_map.get(label)
        if mapped:
            return mapped
        stripped = text.strip()
        if re.match(r"^(ข้อ\s*[๐-๙0-9]+|หมวด\s*[๐-๙0-9]+|บทเฉพาะกาล)", stripped):
            return "section_header"
        if re.match(r"^(-\s|•\s|–\s|\([๐-๙0-9a-zA-Z]+\)\s)", stripped):
            return "list_item"
        return "paragraph"

    def _docling_table_to_block(
        self, item, page_no: int, order: int, bbox
    ) -> dict | None:
        try:
            grid = item.data.grid
            rows: list[list[dict]] = []
            for row in grid:
                cells = [
                    {
                        "text":      str(cell.text or "").strip(),
                        "colspan":   cell.col_span,
                        "rowspan":   cell.row_span,
                        "alignment": None,
                    }
                    for cell in row
                ]
                if any(c["text"] for c in cells):
                    rows.append(cells)

            if not rows:
                return None

            headers  = [c["text"] for c in rows[0]]
            body     = [[c["text"] for c in r] for r in rows[1:]]
            raw_text = "\n".join("\t".join(c["text"] for c in r) for r in rows)
            html     = self._render_table_html(rows)

            return {
                "block_id":      f"{page_no}-{order}",
                "type":          "table",
                "reading_order": order,
                "raw_text":      raw_text,
                "bbox":          bbox,
                "confidence":    0.98,
                "flags":         ["docling", "table"],
                "meta": {
                    "table": {
                        "headers": headers,
                        "rows":    body,
                        "cells":   rows,
                        "html":    html,
                        "text":    raw_text,
                    },
                    "layout": {
                        "bbox":              bbox,
                        "reading_order":     order,
                        "alignment":         None,
                        "indent_left":       None,
                        "indent_first_line": None,
                        "indent_hanging":    None,
                        "tabs":              [],
                    },
                },
            }
        except Exception:
            return None

    def _docling_image_to_block(
        self, item, page_no: int, order: int, document_id: str, bbox
    ) -> dict | None:
        try:
            import io
            pil_image = item.image.pil_image
            if pil_image is None:
                return None
            buf = io.BytesIO()
            pil_image.save(buf, format="PNG")
            data = buf.getvalue()
            img_path = self._save_image(data, "png", document_id, f"p{page_no:03d}-img{order:04d}")
            data_uri = _bytes_to_data_uri(data, "png")
            return {
                "block_id":      f"{page_no}-{order}",
                "type":          "image",
                "reading_order": order,
                "raw_text":      "",
                "bbox":          bbox,
                "confidence":    1.0,
                "flags":         ["docling"],
                "meta": {
                    "image_path":    str(img_path),
                    "image_data_uri": data_uri,
                    "source":        "docling",
                },
            }
        except Exception:
            return None

    # ═════════════════════════════════════════════════════════════════════════
    # Tier 3 — PyMuPDF fallback
    # ═════════════════════════════════════════════════════════════════════════

    def _extract_with_pymupdf(
        self, file_path: Path, document_id: str
    ) -> list[tuple[int, list[dict]]]:
        doc = fitz.open(file_path)
        pages: list[tuple[int, list[dict]]] = []
        for page_index, page in enumerate(doc, start=1):
            blocks = self._pymupdf_page_blocks(page, page_index, document_id)
            pages.append((page_index, blocks))
        doc.close()
        return pages

    def _pymupdf_page_blocks(
        self, page, page_index: int, document_id: str
    ) -> list[dict]:
        """Extract blocks from a single PyMuPDF page.

        NOTE: PyMuPDF อ่าน Thai ToUnicode CMap ผิดในบาง PDF ทำให้ได้ "ส านัก"
        แทน "สำนัก"  — ใช้เส้นทางนี้เฉพาะเมื่อ tier 1 และ tier 2 ล้มเหลวเท่านั้น
        """
        blocks: list[dict] = []
        reading_order = 1

        page_rect     = page.rect
        page_width    = page_rect.width
        page_center_x = page_rect.x0 + page_width / 2.0
        left_margin_x = page_rect.x0 + page_width * 0.08

        try:
            tables = page.find_tables()
            table_rects = [t.bbox for t in tables] if tables else []
        except Exception:
            table_rects = []

        text_dict = page.get_text("dict")

        for block in text_dict.get("blocks", []):
            # image block
            if block["type"] == 1:
                img_block = self._pymupdf_image_block(
                    block, page_index, reading_order, document_id
                )
                if img_block:
                    blocks.append(img_block)
                    reading_order += 1
                continue

            if block["type"] != 0:
                continue

            block_rect = block["bbox"]
            if any(self._rects_overlap(block_rect, tr) for tr in table_rects):
                continue

            # join spans per-line (mitigates CMap splitting)
            line_texts: list[str] = []
            for line in block.get("lines", []):
                span_parts = [
                    s.get("text", "").strip()
                    for s in line.get("spans", [])
                    if s.get("text", "").strip()
                ]
                if span_parts:
                    lt = _join_thai_spans(span_parts)
                    if lt.strip():
                        line_texts.append(lt)

            if not line_texts:
                continue
            full_text = "".join(line_texts)
            if not full_text.strip():
                continue

            bx0, _by0, bx1, _by1 = block_rect
            is_centered = abs((bx0 + bx1) / 2 - page_center_x) < page_width * 0.10
            alignment   = "center" if is_centered else None
            indent_pt   = bx0 - left_margin_x
            indent_left = int(indent_pt * 20) if indent_pt > 2 else None
            block_type  = self._classify_pdf_block(full_text, is_centered)

            layout = {
                "bbox":              list(block_rect),
                "reading_order":     reading_order,
                "alignment":         alignment,
                "indent_left":       indent_left,
                "indent_first_line": None,
                "indent_hanging":    None,
                "tabs":              [],
            }
            blocks.append({
                "block_id":      f"{page_index}-{reading_order}",
                "type":          block_type,
                "reading_order": reading_order,
                "raw_text":      full_text,
                "bbox":          list(block_rect),
                "confidence":    0.99,
                "flags":         ["pymupdf_fallback"],
                "meta":          {"layout": layout},
            })
            reading_order += 1

        # PyMuPDF table extraction
        for i, table in enumerate(page.find_tables() or []):
            tb = self._pymupdf_table_block(table, page_index, reading_order + i)
            if tb:
                blocks.append(tb)

        # absolute fallback — plain text
        if not blocks:
            raw = page.get_text("text")
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            blocks = [
                {
                    "block_id":      f"{page_index}-{idx}",
                    "type":          "paragraph",
                    "reading_order": idx,
                    "raw_text":      line,
                    "bbox":          None,
                    "confidence":    0.99,
                    "flags":         ["pymupdf_fallback"],
                }
                for idx, line in enumerate(lines, start=1)
            ]

        return blocks

    def _pymupdf_image_block(
        self, block: dict, page_index: int, reading_order: int, document_id: str
    ) -> dict | None:
        try:
            img_bytes: bytes = block.get("image", b"")
            if not img_bytes:
                return None
            width  = block.get("width",  0)
            height = block.get("height", 0)
            if width < 32 or height < 32:
                return None
            ext      = block.get("ext", "png")
            img_name = f"p{page_index:03d}-img{reading_order:04d}"
            img_path = self._save_image(img_bytes, ext, document_id, img_name)
            data_uri = _bytes_to_data_uri(img_bytes, ext)
            return {
                "block_id":      f"{page_index}-{reading_order}",
                "type":          "image",
                "reading_order": reading_order,
                "raw_text":      "",
                "bbox":          list(block.get("bbox", [])),
                "confidence":    1.0,
                "flags":         [],
                "meta": {
                    "image_path":    str(img_path),
                    "image_data_uri": data_uri,
                    "width":          width,
                    "height":         height,
                    "source":         "pdf_embedded",
                },
            }
        except Exception:
            return None

    def _pymupdf_table_block(
        self, table, page_index: int, reading_order: int
    ) -> dict | None:
        try:
            table_data = table.extract()
            if not table_data:
                return None
            rows = [
                [
                    {"text": str(c or "").strip(), "colspan": 1, "rowspan": 1, "alignment": None}
                    for c in row
                ]
                for row in table_data
            ]
            rows = [r for r in rows if r]
            if not rows:
                return None

            headers  = [c["text"] for c in rows[0]]
            body     = [[c["text"] for c in r] for r in rows[1:]]
            html     = self._render_table_html(rows)
            raw_text = "\n".join("\t".join(c["text"] for c in r) for r in rows)

            return {
                "block_id":      f"{page_index}-{reading_order}",
                "type":          "table",
                "reading_order": reading_order,
                "raw_text":      raw_text,
                "bbox":          list(table.bbox),
                "confidence":    0.98,
                "flags":         ["pdf_table"],
                "meta": {
                    "table": {
                        "headers": headers,
                        "rows":    body,
                        "cells":   rows,
                        "html":    html,
                        "text":    raw_text,
                    },
                    "layout": {
                        "bbox":              list(table.bbox),
                        "reading_order":     reading_order,
                        "alignment":         None,
                        "indent_left":       None,
                        "indent_first_line": None,
                        "indent_hanging":    None,
                        "tabs":              [],
                    },
                },
            }
        except Exception:
            return None

    # ─────────────────────────────────────────────────────────────────────────
    # Shared helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _classify_pdf_block(self, text: str, is_centered: bool) -> str:
        """Classify PDF text block type based on content and position."""
        if is_centered:
            return "title"
        stripped = text.strip()
        if re.match(
            r"^(ข้อ\s*[๐-๙0-9]+|หมวด\s*[๐-๙๑-๙0-9]+|หมวดที่\s*[๐-๙0-9]+|บทเฉพาะกาล)",
            stripped,
        ):
            return "section_header"
        if re.match(r"^(-\s|–\s|•\s|\([๐-๙0-9a-zA-Z]+\)\s)", stripped):
            return "list_item"
        return "paragraph"

    @staticmethod
    def _rects_overlap(
        rect1: list | tuple, rect2: list | tuple, threshold: float = 0.1
    ) -> bool:
        if not rect1 or not rect2:
            return False
        x0_1, y0_1, x1_1, y1_1 = rect1
        x0_2, y0_2, x1_2, y1_2 = rect2
        ix0, iy0 = max(x0_1, x0_2), max(y0_1, y0_2)
        ix1, iy1 = min(x1_1, x1_2), min(y1_1, y1_2)
        if ix1 < ix0 or iy1 < iy0:
            return False
        return (ix1 - ix0) * (iy1 - iy0) > (x1_1 - x0_1) * (y1_1 - y0_1) * threshold

    # ═════════════════════════════════════════════════════════════════════════
    # DOCX extraction
    # ═════════════════════════════════════════════════════════════════════════

    def _extract_docx_blocks(self, file_path: Path, document_id: str) -> list[dict]:
        with zipfile.ZipFile(file_path) as archive:
            rel_map: dict[str, str] = {}
            rel_path = "word/_rels/document.xml.rels"
            if rel_path in archive.namelist():
                with archive.open(rel_path) as fh:
                    for rel in ET.parse(fh).getroot():
                        if rel.get("Type", "").endswith("/image"):
                            rid    = rel.get("Id", "")
                            target = rel.get("Target", "").lstrip("./")
                            if not target.startswith("word/"):
                                target = "word/" + target
                            rel_map[rid] = target

            with archive.open("word/document.xml") as fh:
                root = ET.parse(fh).getroot()

            body = root.find("w:body", self.NAMESPACES)
            if body is None:
                return []

            blocks: list[dict] = []
            reading_order = 1

            for child in body:
                tag   = self._local_name(child.tag)
                block = None

                if tag == "p":
                    img = self._parse_docx_image(
                        child, archive, rel_map, document_id, reading_order
                    )
                    block = img if img is not None else self._parse_docx_paragraph(
                        child, reading_order
                    )
                elif tag == "tbl":
                    block = self._parse_docx_table(child, reading_order)

                if block is None:
                    continue
                blocks.append(block)
                reading_order += 1

        return blocks

    def _parse_docx_image(
        self, paragraph, archive, rel_map, document_id, reading_order
    ) -> dict | None:
        REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        rid = None
        for node in paragraph.iter():
            rid = node.get(f"{{{REL_NS}}}embed")
            if rid:
                break
        if not rid or rid not in rel_map:
            return None
        zip_path = rel_map[rid]
        if zip_path not in archive.namelist():
            return None
        img_data = archive.read(zip_path)
        ext      = Path(zip_path).suffix
        img_name = f"img-{reading_order:04d}"
        img_path = self._save_image(img_data, ext, document_id, img_name)
        data_uri = _bytes_to_data_uri(img_data, ext)
        return {
            "block_id":      f"1-{reading_order}",
            "type":          "image",
            "reading_order": reading_order,
            "raw_text":      "",
            "bbox":          None,
            "confidence":    1.0,
            "flags":         [],
            "meta": {
                "image_path":    str(img_path),
                "image_data_uri": data_uri,
                "source":        "docx_embedded",
            },
        }

    def _parse_docx_paragraph(self, paragraph, reading_order: int) -> dict | None:
        text   = self._extract_paragraph_text(paragraph)
        layout = self._extract_paragraph_layout(paragraph)
        if text.strip() == "":
            return None
        return {
            "block_id":      f"1-{reading_order}",
            "type":          self._classify_paragraph(text, layout, reading_order),
            "reading_order": reading_order,
            "raw_text":      text,
            "bbox":          None,
            "confidence":    0.98,
            "flags":         [],
            "meta":          {"layout": layout},
        }

    def _parse_docx_table(self, table, reading_order: int) -> dict | None:
        rows: list[list[dict]]     = []
        active_merges: dict[int, dict] = {}
        flattened: list[list[str]] = []

        for row in table.findall("w:tr", self.NAMESPACES):
            parsed_row: list[dict] = []
            flat_row:   list[str]  = []
            next_merges: dict[int, dict] = {}
            col = 0

            for cell in row.findall("w:tc", self.NAMESPACES):
                parsed_cell   = self._parse_table_cell(cell)
                colspan       = parsed_cell["colspan"]
                v_merge_state = parsed_cell.pop("v_merge_state")

                if v_merge_state == "continue":
                    mc = active_merges.get(col)
                    if mc is not None:
                        mc["rowspan"] += 1
                        for off in range(colspan):
                            next_merges[col + off] = mc
                    col += colspan
                    continue

                parsed_row.append(parsed_cell)
                flat_row.append(parsed_cell["text"])

                if v_merge_state == "restart":
                    for off in range(colspan):
                        next_merges[col + off] = parsed_cell

                col += colspan

            if parsed_row:
                rows.append(parsed_row)
                flattened.append(flat_row)

            active_merges = next_merges

        if not rows:
            return None

        payload = self._build_docx_table_payload(rows, flattened)
        return {
            "block_id":      f"1-{reading_order}",
            "type":          "table",
            "reading_order": reading_order,
            "raw_text":      payload["text"],
            "bbox":          None,
            "confidence":    0.99,
            "flags":         [],
            "meta": {
                "table":  payload,
                "layout": {
                    "bbox":              None,
                    "reading_order":     reading_order,
                    "alignment":         None,
                    "indent_left":       None,
                    "indent_first_line": None,
                    "indent_hanging":    None,
                    "tabs":              [],
                },
            },
        }

    def _extract_paragraph_text(self, paragraph) -> str:
        parts: list[str] = []
        for node in paragraph.iter():
            tag = self._local_name(node.tag)
            if tag == "t" and node.text:
                parts.append(node.text)
            elif tag == "tab":
                parts.append("\t")
            elif tag in {"br", "cr"}:
                parts.append("\n")
        return "".join(parts).replace("\u00a0", " ").strip("\n")

    def _extract_paragraph_layout(self, paragraph) -> dict:
        pPr = paragraph.find("w:pPr", self.NAMESPACES)
        alignment = indent_left = indent_first_line = indent_hanging = None
        tabs: list[dict] = []
        if pPr is not None:
            jc  = pPr.find("w:jc",  self.NAMESPACES)
            ind = pPr.find("w:ind", self.NAMESPACES)
            if jc  is not None:
                alignment = self._word_attr(jc, "val")
            if ind is not None:
                indent_left       = self._parse_int_attr(ind, "left")
                indent_first_line = self._parse_int_attr(ind, "firstLine")
                indent_hanging    = self._parse_int_attr(ind, "hanging")
            for tab in pPr.findall("w:tabs/w:tab", self.NAMESPACES):
                pos = self._parse_int_attr(tab, "pos")
                if pos is not None:
                    tabs.append({
                        "align":    self._word_attr(tab, "val") or "left",
                        "position": pos,
                    })
        return {
            "bbox":              None,
            "reading_order":     None,
            "alignment":         alignment,
            "indent_left":       indent_left,
            "indent_first_line": indent_first_line,
            "indent_hanging":    indent_hanging,
            "tabs":              tabs,
        }

    def _parse_table_cell(self, cell) -> dict:
        tcPr          = cell.find("w:tcPr", self.NAMESPACES)
        colspan       = 1
        v_merge_state = None
        if tcPr is not None:
            gs = tcPr.find("w:gridSpan", self.NAMESPACES)
            vm = tcPr.find("w:vMerge",   self.NAMESPACES)
            if gs is not None:
                colspan = int(self._word_attr(gs, "val") or "1")
            if vm is not None:
                v_merge_state = self._word_attr(vm, "val") or "continue"
        text = "\n".join(
            part for part in (
                self._extract_paragraph_text(p).strip()
                for p in cell.findall("w:p", self.NAMESPACES)
            ) if part
        )
        return {
            "text":          text,
            "colspan":       colspan,
            "rowspan":       1,
            "alignment":     self._extract_cell_alignment(cell),
            "v_merge_state": v_merge_state,
        }

    def _extract_cell_alignment(self, cell) -> str | None:
        for p in cell.findall("w:p", self.NAMESPACES):
            al = self._extract_paragraph_layout(p).get("alignment")
            if al is not None:
                return str(al)
        return None

    def _build_docx_table_payload(
        self, rows: list[list[dict]], flattened: list[list[str]]
    ) -> dict:
        headers  = flattened[0] if flattened else []
        body     = flattened[1:]
        html     = self._render_table_html(rows)
        raw_text = "\n".join("\t".join(c for c in r if c) for r in flattened)
        return {"headers": headers, "rows": body, "cells": rows, "html": html, "text": raw_text}

    def _render_table_html(self, rows: list[list[dict]]) -> str:
        html_rows: list[str] = []
        for ri, row in enumerate(rows):
            cells: list[str] = []
            tag = "th" if ri == 0 else "td"
            for cell in row:
                attrs: list[str] = []
                if cell.get("colspan", 1) > 1:
                    attrs.append(f' colspan="{cell["colspan"]}"')
                if cell.get("rowspan", 1) > 1:
                    attrs.append(f' rowspan="{cell["rowspan"]}"')
                if cell.get("alignment"):
                    al = escape_html(str(cell["alignment"]))
                    attrs.append(f' style="text-align:{al};"')
                content = escape_html(str(cell.get("text", ""))).replace("\n", "<br>")
                cells.append(f'<{tag}{"".join(attrs)}>{content}</{tag}>')
            html_rows.append("<tr>" + "".join(cells) + "</tr>")
        return "<table><tbody>" + "".join(html_rows) + "</tbody></table>"

    def _classify_paragraph(self, text: str, layout: dict, reading_order: int) -> str:
        stripped  = text.strip()
        alignment = layout.get("alignment")
        if alignment == "center":
            return "title" if reading_order <= 4 else "section_header"
        if re.match(r"^(ข้อ\s*[๐-๙0-9]+|ข้อ[๐-๙0-9]+)", stripped):
            return "section_header"
        if re.match(r"^(\([๐-๙0-9]+\)|-|•)", stripped):
            return "list_item"
        return "paragraph"

    @staticmethod
    def _local_name(tag: str) -> str:
        return tag.split("}", 1)[-1]

    def _word_attr(self, node, name: str) -> str | None:
        return node.get(f"{{{self.WORD_NS}}}{name}")

    def _parse_int_attr(self, node, name: str) -> int | None:
        v = self._word_attr(node, name)
        return None if not v else int(v)
