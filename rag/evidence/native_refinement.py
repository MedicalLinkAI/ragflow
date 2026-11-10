"""Refine merged DeepDoc amount spans only with exact native PDF evidence.

The immutable DeepDoc pages stay unchanged. Derived children and their parent
IDs/boxes are returned as part of the extraction artifact for audit/replay.
"""
from copy import deepcopy
from io import BytesIO
import logging
import re

from rag.evidence.facts import normalize

MERGED_AMOUNTS = re.compile(r'[+-]?\d[\d,]*\.\d+(?:\s+[+-]?\d[\d,]*\.\d+){1,5}')


def split_with_native_words(line, words):
    """No proportional boxes, OCR corrections or unmatched PDF values allowed."""
    expected = line['text'].strip().split()
    if not MERGED_AMOUNTS.fullmatch(line['text'].strip()):
        return []
    x0, y0, x1, y1 = line['bbox']
    candidates = [w for w in words if w.get('upright', True)
                  and x0-3 <= w['x0'] < w['x1'] <= x1+3
                  and y0-3 <= w['top'] < w['bottom'] <= y1+3]
    candidates.sort(key=lambda w: w['x0'])
    if len(candidates) != len(expected) or any(normalize(w['text']) != normalize(token)
                                               for w, token in zip(candidates, expected)):
        return []
    if any(a['x1'] >= b['x0'] for a, b in zip(candidates, candidates[1:])):
        return []
    return [{**line, 'id': f"{line['id']}:native:{n}", 'text': word['text'],
             'bbox': [word['x0'], word['top'], word['x1'], word['bottom']],
             'source': 'pdf_native_verified', 'parent_line_id': line['id'], 'column': None}
            for n, word in enumerate(candidates)]


def refine_merged_values(document, binary):
    """Read native text only on affected pages; never invoke OCR or an LLM."""
    refined = None
    records = []
    for page_number, page in enumerate(document['pages']):
        table_ids = {key for table in page.get('tables', []) for key in table['line_ids']}
        merged = [line for line in page.get('lines', []) if line['id'] in table_ids
                  and MERGED_AMOUNTS.fullmatch(line['text'].strip())]
        if not merged:
            continue
        # Same CropBox/rotation normalization as DeepDoc's evidence adapter.
        try:
            import pdfplumber
            from rag.evidence.geometry import normalize_window
            normalized, metadata, _ = normalize_window(binary, page['page_index'], 1)
            geometry = metadata[0]
            if abs(geometry['width']-page['width']) > .01 or abs(geometry['height']-page['height']) > .01:
                continue
            with pdfplumber.open(BytesIO(normalized)) as pdf:
                words = pdf.pages[0].extract_words(x_tolerance=1, y_tolerance=2)
        except Exception as error:
            logging.warning('Native evidence refinement unavailable on page %s: %s', page['page_index'], type(error).__name__)
            continue
        replacements = {}
        for line in merged:
            children = split_with_native_words(line, words)
            if children:
                replacements[line['id']] = children
                records.append({'page_index': page['page_index'], 'parent_line_id': line['id'],
                                'parent_text': line['text'], 'parent_bbox': line['bbox'],
                                'method': 'pdf_native_exact_tokens', 'children': children})
        if not replacements:
            continue
        if refined is None:
            refined = deepcopy(document)
        target = refined['pages'][page_number]
        # Retain parents and add native source fragments; each child is backed
        # by its exact glyph box, rather than an estimated partition of a line.
        target['lines'].extend(child for children in replacements.values() for child in children)
        for table in target.get('tables', []):
            table['line_ids'] = [child['id'] for key in table['line_ids']
                                 for child in replacements.get(key, [{'id': key}])]
    return refined or document, records
