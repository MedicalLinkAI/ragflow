"""PDF text-layer evidence for opt-in single-metric model recovery."""


def native_pages(binary, page_count):
    import pymupdf as fitz

    pages = []
    total_chars = 0
    with fitz.open(stream=binary, filetype="pdf") as pdf:
        if pdf.needs_pass or len(pdf) != page_count or not 1 <= page_count <= 600:
            raise ValueError("native_evidence_document_invalid")
        for index, page in enumerate(pdf):
            lines = []
            frame = page.rect
            # Keep source lines separate, including adjacent cells. Coordinates
            # returned by get_text are unrotated, unlike the displayed page.
            for block in page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES, sort=True)["blocks"]:
                for line in block.get("lines", []):
                    text = "".join(span["text"] for span in line["spans"]).strip()
                    box = (fitz.Rect(line["bbox"]) * page.rotation_matrix) & frame
                    if not text or box.is_empty:
                        continue
                    total_chars += len(text)
                    if total_chars > 5000000 or len(lines) >= 10000:
                        raise ValueError("native_evidence_limit")
                    lines.append({"id": f"pdf-{index}-{len(lines)}", "text": text, "bbox": list(box)})
            pages.append({"page_index": index, "width": frame.width, "height": frame.height, "coordinate_space": "display_points", "lines": lines, "tables": []})
    if not total_chars:
        raise ValueError("native_text_missing")
    return pages
