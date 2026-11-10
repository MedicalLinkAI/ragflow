import unittest

from rag.evidence.retrieval import build_packet


class SourcePriorityTests(unittest.TestCase):
    def test_first_configured_section_precedes_repeated_lower_priority_sections(self):
        pages = [
            {
                "page_index": i,
                "width": 400,
                "height": 600,
                "tables": [],
                "lines": [{"id": f"p{i}:l0", "text": "封面" if i == 0 else "首选章节 股份总数" if i == 8 else "次选章节 股份总数 总股本", "bbox": [10, 10, 300, 30]}],
            }
            for i in range(10)
        ]
        target = {
            "id": "shares",
            "name": "总股本",
            "scope": "report",
            "period_kind": "none",
            "source_hints": ["首选章节", "次选章节"],
            "aliases": ["股份总数"],
            "execution": {"kind": "scalar", "fields": [{"key": "value", "label": "股份总数", "type": "text"}]},
        }
        packet, _ = build_packet({"pages": pages, "page_count": 10}, target, token_counter=len)
        self.assertIn(9, packet["coverage"]["selected_pages"])


if __name__ == "__main__":
    unittest.main()
