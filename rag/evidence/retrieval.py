"""Document-local candidate packets; pages are discovered, never configured."""

from __future__ import annotations

from rag.evidence.facts import normalize, report_year
from rag.evidence.v2_contract import digest, validate_spec


def build_packet(document, spec, retrieval_round=0, token_counter=None, max_tokens=32000):
    metric, execution = validate_spec(spec)
    if token_counter is None:
        from common.token_utils import encoder

        def token_counter(text):
            return len(encoder.encode(text))

    import json

    pages = document["pages"]
    hints = list(dict.fromkeys(metric.source_hints + execution.get("identity_hints", [])))
    aliases = list(dict.fromkeys(metric.aliases + [metric.name] + [s for f in execution["fields"] for s in [f["label"], *f.get("aliases", [])]]))
    scored = []
    for i, page in enumerate(pages):
        text = normalize(" ".join(line["text"] for line in page["lines"]))
        anchor_score = sum(30 * (len(hints) - rank) for rank, hint in enumerate(hints) if normalize(hint) in text)
        value_score = sum(5 for hint in aliases if len(normalize(hint)) > 1 and normalize(hint) in text)
        if anchor_score or value_score:
            scored.append((anchor_score + value_score, i))
    scored.sort(key=lambda item: (-item[0], item[1]))
    candidates = []
    for _, index in scored[: (8 if retrieval_round else 4)]:
        for n in [index, index + 1, index - 1]:
            if 0 <= n < len(pages) and n not in candidates:
                candidates.append(n)
    # Subject/report-title context, with a small bounded cost, is always retained.
    candidates = list(dict.fromkeys([0, *candidates]))
    selected, lookup, omitted = [], {}, []
    base = {"indicator": spec, "report_year": report_year(pages), "pages": []}
    for n in candidates:
        page = pages[n]
        lines = []
        for index, line in enumerate(page["lines"]):
            alias = f"L{page['page_index'] + 1}_{index}"
            lines.append({"id": alias, "text": line["text"], "row": line.get("row"), "table": line.get("table_layout"), "xy": [round(v, 1) for v in line["bbox"]]})
        packet_page = {"page": page["page_index"] + 1, "width": page["width"], "height": page["height"], "lines": lines}
        proposed = {**base, "pages": [*selected, packet_page]}
        if token_counter(json.dumps(proposed, ensure_ascii=False)) > max_tokens:
            omitted.append(page["page_index"] + 1)
            continue
        selected.append(packet_page)
        for index, line in enumerate(page["lines"]):
            lookup[f"L{page['page_index'] + 1}_{index}"] = (page, line)
    packet = {**base, "pages": sorted(selected, key=lambda p: p["page"])}
    packet["coverage"] = {
        "selected_pages": [p["page"] for p in packet["pages"]],
        "omitted_pages": omitted,
        "budget_incomplete": bool(omitted),
        "retrieval_round": retrieval_round,
        "document_pages": len(pages),
        "scope": "selected_sections_and_tables",
        "full_document_absence_proven": False,
    }
    packet["input_token_estimate"] = token_counter(json.dumps(packet, ensure_ascii=False))
    packet["tokenizer"] = "cl100k_base_estimate"
    packet["packet_hash"] = digest(packet)
    return packet, lookup
