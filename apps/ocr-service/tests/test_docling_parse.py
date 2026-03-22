#!/usr/bin/env python3
"""
test_docling_parse.py — ทดสอบว่า docling-parse อ่าน Thai PDF ได้ถูกต้อง

วิธีรัน (ภายใน container หรือ venv ที่ติดตั้ง requirements แล้ว):
    python test_docling_parse.py path/to/your.pdf

ผลที่คาดหวัง:
    - ไม่มี "ส านัก" หรือ "ก าหนด" (สระลอย)
    - มี "สำนัก" และ "กำหนด" แทน
    - แต่ละ word มี bbox พิกัดจริง
"""
from __future__ import annotations

import sys
import json
from pathlib import Path


def check_docling_parse_installed() -> bool:
    try:
        from docling_parse.pdf_parser import DoclingPdfParser  # noqa: F401
        from docling_core.types.doc.page import TextCellUnit    # noqa: F401
        return True
    except ImportError as e:
        print(f"[ERROR] docling-parse not installed: {e}")
        print("       Install with: pip install docling-parse>=3.0.0")
        return False


def extract_with_docling_parse(pdf_path: str) -> list[dict]:
    """Extract text from PDF using docling-parse, return page/block structure."""
    from docling_parse.pdf_parser import DoclingPdfParser, PdfDocument
    from docling_core.types.doc.page import TextCellUnit

    parser   = DoclingPdfParser()
    pdf_doc  = parser.load(path_or_stream=pdf_path)
    results  = []

    for page_no, pred_page in pdf_doc.iterate_pages():
        page_w  = float(pred_page.size.width)
        page_h  = float(pred_page.size.height)

        # ── collect words ──────────────────────────────────────────────────
        words = sorted(
            pred_page.iterate_cells(unit_type=TextCellUnit.WORD),
            key=lambda w: (float(w.rect.t), float(w.rect.l)),
        )

        # ── group into lines ───────────────────────────────────────────────
        LINE_Y_THRESHOLD = 4.0
        raw_lines: list[list] = []
        current_line: list    = []
        last_y: float | None  = None

        for word in words:
            y = float(word.rect.t)
            if last_y is None or abs(y - last_y) > LINE_Y_THRESHOLD:
                if current_line:
                    raw_lines.append(current_line)
                current_line = []
                last_y = y
            current_line.append(word)
        if current_line:
            raw_lines.append(current_line)

        # ── group lines into paragraphs ────────────────────────────────────
        PARA_GAP = 14.0
        para_groups: list[list[list]] = []

        for line in raw_lines:
            line_top = float(min(w.rect.t for w in line))
            if para_groups:
                prev_last_line = para_groups[-1][-1]
                prev_bottom    = float(max(w.rect.b for w in prev_last_line))
                if (line_top - prev_bottom) < PARA_GAP:
                    para_groups[-1].append(line)
                    continue
            para_groups.append([line])

        # ── build blocks ───────────────────────────────────────────────────
        blocks = []
        for order, para_lines in enumerate(para_groups, start=1):
            all_words = [w for line in para_lines for w in line]
            text = "".join(w.text for w in all_words)
            if not text.strip():
                continue
            blocks.append({
                "order":   order,
                "text":    text,
                "bbox": {
                    "x0": float(min(w.rect.l for w in all_words)),
                    "y0": float(min(w.rect.t for w in all_words)),
                    "x1": float(max(w.rect.r for w in all_words)),
                    "y1": float(max(w.rect.b for w in all_words)),
                },
            })

        results.append({
            "page_no":    page_no,
            "page_size":  {"w": page_w, "h": page_h},
            "word_count": len(words),
            "blocks":     blocks,
        })

    return results


def check_thai_sara_am(text: str) -> tuple[list[str], list[str]]:
    """ตรวจหาคำที่มีสระลอย (OCR error) vs คำที่ถูกต้อง."""
    import re

    # pattern ที่ควรไม่มี (สระลอย — OCR error จาก PyMuPDF)
    bad_patterns = [
        r"ส านัก",   # สำนัก
        r"ก าหนด",   # กำหนด
        r"ด าเนิน",  # ดำเนิน
        r"ท า(?!รก|ยาก|นา)",    # ทำ (ยกเว้น ทารก, ทายาก, ทานา)
        r"น า(?!ม)",  # นำ (ยกเว้น นาม)
        r"ช าระ",    # ชำระ
        r"จ านวน",   # จำนวน
        r"อ านาจ",   # อำนาจ
    ]

    # คำที่ควรมี (docling-parse อ่านถูกต้อง)
    good_patterns = [
        r"สำนัก",
        r"กำหนด",
        r"ดำเนิน",
        r"ทำ",
        r"นำ",
        r"ชำระ",
        r"จำนวน",
        r"อำนาจ",
    ]

    found_bad  = [p for p in bad_patterns  if re.search(p, text)]
    found_good = [p for p in good_patterns if re.search(p, text)]
    return found_bad, found_good


def main():
    if len(sys.argv) < 2:
        print("Usage: python test_docling_parse.py <path-to-pdf>")
        sys.exit(1)

    pdf_path = sys.argv[1]
    if not Path(pdf_path).exists():
        print(f"[ERROR] File not found: {pdf_path}")
        sys.exit(1)

    print(f"\n{'='*60}")
    print(f"Testing docling-parse on: {pdf_path}")
    print(f"{'='*60}\n")

    # ── check installation ─────────────────────────────────────────────────
    if not check_docling_parse_installed():
        sys.exit(1)
    print("[OK] docling-parse installed\n")

    # ── extract ────────────────────────────────────────────────────────────
    try:
        pages = extract_with_docling_parse(pdf_path)
    except Exception as e:
        print(f"[ERROR] Extraction failed: {e}")
        import traceback; traceback.print_exc()
        sys.exit(1)

    print(f"[OK] Extracted {len(pages)} page(s)\n")

    # ── print results ──────────────────────────────────────────────────────
    all_text = ""
    for page in pages:
        print(f"── Page {page['page_no']} "
              f"({page['page_size']['w']:.0f}×{page['page_size']['h']:.0f} pt, "
              f"{page['word_count']} words, "
              f"{len(page['blocks'])} blocks)")
        for blk in page["blocks"][:5]:  # แสดงแค่ 5 blocks แรกต่อหน้า
            preview = blk["text"][:80].replace("\n", " ")
            print(f"   [{blk['order']:02d}] {preview}")
        if len(page["blocks"]) > 5:
            print(f"   ... +{len(page['blocks'])-5} more blocks")
        print()
        all_text += " ".join(b["text"] for b in page["blocks"]) + " "

    # ── sara-am check ──────────────────────────────────────────────────────
    print(f"{'─'*60}")
    print("Thai sara-am quality check:")
    bad_found, good_found = check_thai_sara_am(all_text)

    if bad_found:
        print(f"  [WARN] Found {len(bad_found)} sara-am error pattern(s):")
        for p in bad_found:
            print(f"         {p!r}")
    else:
        print("  [OK] No sara-am errors (ส านัก etc.) detected")

    if good_found:
        print(f"  [OK] Found {len(good_found)} correct sara-am pattern(s):")
        for p in good_found:
            print(f"         {p!r}")

    # ── summary ────────────────────────────────────────────────────────────
    total_blocks = sum(len(p["blocks"]) for p in pages)
    total_words  = sum(p["word_count"]  for p in pages)
    print(f"\n{'='*60}")
    print(f"Summary: {len(pages)} pages, {total_blocks} blocks, {total_words} words")
    status = "PASS" if not bad_found else "WARN (sara-am errors present)"
    print(f"Status: {status}")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    main()
