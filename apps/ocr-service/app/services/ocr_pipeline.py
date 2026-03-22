from __future__ import annotations

import logging
import warnings
from pathlib import Path

import fitz  # PyMuPDF
import cv2
import numpy as np

# Suppress torch pin_memory warnings when running on CPU
warnings.filterwarnings("ignore", message=".*pin_memory.*")

logger = logging.getLogger(__name__)


class OcrPipeline:
    """EasyOCR-based pipeline for scanned PDF pages.

    GPU behaviour is controlled by ``Settings.gpu_enabled``:
    - USE_GPU=auto  → use CUDA if torch.cuda.is_available()
    - USE_GPU=true  → force CUDA (raise if unavailable)
    - USE_GPU=false → force CPU
    """

    def __init__(self, data_root: Path) -> None:
        self.data_root = data_root
        self._reader = None
        self._gpu_enabled: bool | None = None  # resolved lazily

    # ── public API ────────────────────────────────────────────────────────────

    def extract_scanned_pdf(self, file_path: Path, document_id: str) -> list[dict]:
        doc = fitz.open(file_path)
        pages: list[dict] = []

        for page_index, page in enumerate(doc, start=1):
            image_path = self._render_page_image(page, document_id, page_index)
            lines = self._ocr_image(image_path)
            table_regions = self._detect_table_regions(image_path)
            blocks = self._group_ocr_results_by_tables(lines, table_regions, page_index)
            pages.append(
                {
                    "page_no": page_index,
                    "image_path": str(image_path),
                    "blocks": blocks,
                }
            )

        doc.close()
        return pages

    # ── table detection (CPU, OpenCV) ─────────────────────────────────────────

    def _detect_table_regions(self, image_path: Path) -> list[dict]:
        try:
            image = cv2.imread(str(image_path))
            if image is None:
                return []

            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            _, binary = cv2.threshold(gray, 150, 255, cv2.THRESH_BINARY)

            h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (40, 1))
            v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, 40))
            h_lines = cv2.morphologyEx(binary, cv2.MORPH_OPEN, h_kernel)
            v_lines = cv2.morphologyEx(binary, cv2.MORPH_OPEN, v_kernel)
            combined = cv2.add(h_lines, v_lines)

            contours, _ = cv2.findContours(combined, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
            regions = []
            for c in contours:
                x, y, w, h = cv2.boundingRect(c)
                if w > 100 and h > 50:
                    regions.append({"x": float(x), "y": float(y), "width": float(w), "height": float(h)})
            return regions
        except Exception:
            return []

    # ── OCR block assembly ────────────────────────────────────────────────────

    def _group_ocr_results_by_tables(
        self, lines: list[dict], table_regions: list[dict], page_index: int
    ) -> list[dict]:
        blocks: list[dict] = []
        used: set[int] = set()
        reading_order = 1

        for region in table_regions:
            table_lines, used = self._collect_lines_in_region(lines, region, used)
            if table_lines:
                block = self._create_table_block_from_lines(table_lines, page_index, reading_order)
                if block:
                    blocks.append(block)
                    reading_order += 1

        reading_order = self._add_remaining_lines(blocks, lines, used, page_index, reading_order)
        return blocks

    def _collect_lines_in_region(
        self, lines: list[dict], region: dict, used: set[int]
    ) -> tuple[list[dict], set[int]]:
        found, new_used = [], set(used)
        for idx, line in enumerate(lines):
            if idx in used:
                continue
            if self._bbox_in_region(line["bbox"], region):
                found.append(line)
                new_used.add(idx)
        return found, new_used

    def _add_remaining_lines(
        self,
        blocks: list[dict],
        lines: list[dict],
        used: set[int],
        page_index: int,
        start_order: int,
    ) -> int:
        order = start_order
        for idx, line in enumerate(lines):
            if idx not in used:
                blocks.append(
                    {
                        "block_id": f"{page_index}-{order}",
                        "type": "paragraph" if order > 1 else "title",
                        "reading_order": order,
                        "raw_text": line["text"],
                        "bbox": line["bbox"],
                        "confidence": line["confidence"],
                        "flags": ["ocr_scan"],
                    }
                )
                order += 1
        return order

    @staticmethod
    def _bbox_in_region(bbox: list | None, region: dict) -> bool:
        if not bbox:
            return False
        x0, y0, x1, y1 = bbox
        rx0, ry0 = region["x"], region["y"]
        rx1, ry1 = rx0 + region["width"], ry0 + region["height"]
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        return rx0 <= cx <= rx1 and ry0 <= cy <= ry1

    # ── table block builder ───────────────────────────────────────────────────

    def _create_table_block_from_lines(
        self, lines: list[dict], page_index: int, reading_order: int
    ) -> dict | None:
        if not lines:
            return None
        sorted_lines = sorted(lines, key=lambda l: (l["bbox"][1], l["bbox"][0]))
        rows = self._group_lines_into_rows(sorted_lines)
        if not rows:
            return None
        table_rows = self._convert_rows_to_cells(rows)
        if not table_rows:
            return None
        return self._build_table_block(table_rows, sorted_lines, page_index, reading_order)

    @staticmethod
    def _group_lines_into_rows(sorted_lines: list[dict]) -> list[list[dict]]:
        rows: list[list[dict]] = []
        current: list[dict] = []
        last_y: float | None = None
        threshold = 30.0

        for line in sorted_lines:
            y = line["bbox"][1]
            if last_y is not None and abs(y - last_y) > threshold:
                if current:
                    rows.append(current)
                current = []
            current.append(line)
            last_y = y

        if current:
            rows.append(current)
        return rows

    @staticmethod
    def _convert_rows_to_cells(rows: list[list[dict]]) -> list[list[dict]]:
        result = []
        for row_lines in rows:
            sorted_row = sorted(row_lines, key=lambda l: l["bbox"][0])
            result.append(
                [{"text": l["text"], "colspan": 1, "rowspan": 1, "alignment": None} for l in sorted_row]
            )
        return result

    def _build_table_block(
        self,
        table_rows: list[list[dict]],
        sorted_lines: list[dict],
        page_index: int,
        reading_order: int,
    ) -> dict:
        headers = [c["text"] for c in table_rows[0]] if table_rows else []
        body = [[c["text"] for c in r] for r in table_rows[1:]] if len(table_rows) > 1 else []
        html = self._build_table_html(table_rows)
        raw_text = "\n".join("\t".join(c["text"] for c in r) for r in table_rows)
        merged_bbox = self._merge_bboxes([l["bbox"] for l in sorted_lines])

        return {
            "block_id": f"{page_index}-{reading_order}",
            "type": "table",
            "reading_order": reading_order,
            "raw_text": raw_text,
            "bbox": merged_bbox,
            "confidence": float(np.mean([l["confidence"] for l in sorted_lines])),
            "flags": ["ocr_scan", "table_detected"],
            "meta": {
                "table": {
                    "headers": headers,
                    "rows": body,
                    "cells": table_rows,
                    "html": html,
                    "text": raw_text,
                },
                "layout": {
                    "bbox": merged_bbox,
                    "reading_order": reading_order,
                    "alignment": None,
                    "indent_left": None,
                    "indent_first_line": None,
                    "indent_hanging": None,
                    "tabs": [],
                },
            },
        }

    @staticmethod
    def _merge_bboxes(bboxes: list) -> list | None:
        valid = [b for b in bboxes if b]
        if not valid:
            return None
        return [
            min(b[0] for b in valid),
            min(b[1] for b in valid),
            max(b[2] for b in valid),
            max(b[3] for b in valid),
        ]

    @staticmethod
    def _build_table_html(rows: list[list[dict]]) -> str:
        html_rows = []
        for ri, row in enumerate(rows):
            tag = "th" if ri == 0 else "td"
            cells = "".join(
                f"<{tag}>{str(c.get('text', '')).replace('<', '&lt;').replace('>', '&gt;')}</{tag}>"
                for c in row
            )
            html_rows.append(f"<tr>{cells}</tr>")
        return "<table><tbody>" + "".join(html_rows) + "</tbody></table>"

    # ── page rendering ────────────────────────────────────────────────────────

    def _render_page_image(self, page: fitz.Page, document_id: str, page_no: int) -> Path:
        page_dir = self.data_root / "pages" / document_id
        page_dir.mkdir(parents=True, exist_ok=True)
        output_path = page_dir / f"page-{page_no}.png"
        # 2× zoom for better OCR accuracy
        pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0))
        pix.save(output_path)
        return output_path

    # ── EasyOCR reader (GPU auto-detect) ──────────────────────────────────────

    def _ocr_image(self, image_path: Path) -> list[dict]:
        reader = self._ensure_reader()
        result = reader.readtext(str(image_path), detail=1, paragraph=True)
        if not result:
            return [{"text": "", "bbox": None, "confidence": 0.0}]

        lines: list[dict] = []
        for item in result:
            if len(item) == 3:
                bbox, text, confidence = item
            elif len(item) == 2:
                bbox, text = item
                confidence = 0.95
            else:
                continue
            xs = [p[0] for p in bbox]
            ys = [p[1] for p in bbox]
            lines.append(
                {
                    "text": str(text).strip(),
                    "bbox": [float(min(xs)), float(min(ys)), float(max(xs)), float(max(ys))],
                    "confidence": float(confidence),
                }
            )
        return lines

    def _ensure_reader(self):
        if self._reader is not None:
            return self._reader

        from app.core.config import get_settings  # avoid circular import at module level

        settings = get_settings()
        gpu = settings.gpu_enabled
        model_dir = settings.easyocr_model_dir

        import easyocr  # type: ignore

        logger.info("Initialising EasyOCR (gpu=%s, model_dir=%s)", gpu, model_dir)
        self._reader = easyocr.Reader(
            ["th", "en"],
            gpu=gpu,
            model_storage_directory=model_dir,
            detector=True,
            recognizer=True,
            verbose=False,
        )
        logger.info("EasyOCR ready (gpu=%s)", gpu)
        return self._reader
