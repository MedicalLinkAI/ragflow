from copy import deepcopy

import pytest

from dsl_versions.deidentify_medlink_extractors import POLICY_HEADING, consolidate_extractor_prompts


def make_dsl():
    dsl = {"components": {}, "graph": {"nodes": []}}
    common = f"{POLICY_HEADING}\nApply the policy."
    for number in range(10):
        key = f"Extractor:{number}"
        prompt = f"Record type {number}\n\n{common}"
        dsl["components"][key] = {"obj": {"component_name": "Extractor", "params": {
            "field_name": "extracted_data_tks", "sys_prompt": prompt,
        }}}
        dsl["graph"]["nodes"].append({"id": key, "data": {"form": {"sys_prompt": prompt}}})
    dsl["components"]["Parser"] = {"obj": {"component_name": "Parser", "params": {"method": "ocr"}}}
    return dsl


def test_extracts_one_policy_and_preserves_effective_prompts():
    original = make_dsl()
    updated, changed = consolidate_extractor_prompts(original)
    assert len(changed) == 10
    assert updated["extractor_common_prompt"] == f"{POLICY_HEADING}\nApply the policy."
    assert consolidate_extractor_prompts(updated) == (updated, [])

    restored = deepcopy(updated)
    common = restored.pop("extractor_common_prompt")
    for key in changed:
        params = restored["components"][key]["obj"]["params"]
        params["sys_prompt"] += f"\n\n{common}"
        form = next(node["data"]["form"] for node in restored["graph"]["nodes"] if node["id"] == key)
        form["sys_prompt"] = params["sys_prompt"]
    assert restored == original


def test_rejects_different_policy_text():
    original = make_dsl()
    params = original["components"]["Extractor:0"]["obj"]["params"]
    params["sys_prompt"] += " Extra rule."
    original["graph"]["nodes"][0]["data"]["form"]["sys_prompt"] = params["sys_prompt"]

    with pytest.raises(ValueError, match="Identity policy differs"):
        consolidate_extractor_prompts(original)
