"""Normalize only the requested PDF window to displayed-page coordinates."""
from io import BytesIO

from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.generic import RectangleObject


def normalize_window(binary: bytes, page_from: int, page_size: int):
    if isinstance(page_from, bool) or not isinstance(page_from, int) or page_from < 0:
        raise ValueError("page_from must be a non-negative integer")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 10:
        raise ValueError("page_size must be between 1 and 10")
    reader = PdfReader(BytesIO(binary), strict=False)
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("password_protected_pdf")
    total = len(reader.pages)
    if page_from >= total:
        raise ValueError("page_from_out_of_range")
    writer, metadata = PdfWriter(), []
    for index in range(page_from, min(total, page_from + page_size)):
        # add_page clones just the page into the writer, avoiding deepcopy of
        # the reader/back references for every page of a large document.
        writer.add_page(reader.pages[index])
        page = writer.pages[-1]
        if float(page.get('/UserUnit', 1)) != 1:
            raise ValueError("unsupported_pdf_user_unit")
        original = {"page_index": index, "source_rotation": int(page.rotation or 0),
                    "source_crop_box": [float(x) for x in page.cropbox],
                    "source_media_box": [float(x) for x in page.mediabox]}
        if page.rotation:
            page.transfer_rotation_to_content()
        left, bottom, right, top = map(float, page.cropbox)
        width, height = round(right - left, 6), round(top - bottom, 6)
        if width <= 0 or height <= 0 or width > 14400 or height > 14400:
            raise ValueError("invalid_or_excessive_page_dimensions")
        page.add_transformation(Transformation().translate(-left, -bottom))
        page.mediabox = RectangleObject([0, 0, width, height])
        page.cropbox = RectangleObject([0, 0, width, height])
        page.rotation = 0
        metadata.append({**original, "width": width, "height": height,
                         "coordinate_space": "display_points", "normalized_rotation": 0,
                         "normalized_translation": [-left, -bottom]})
    output = BytesIO()
    writer.write(output)
    return output.getvalue(), metadata, total
