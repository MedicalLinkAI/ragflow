#!/usr/bin/env python3
"""Move the repeated MedLinkAI identity policy into one DSL field on the local dev canvas.

Run without arguments to preview. Apply with the revision printed by the preview
and a new backup path outside source control. The local pipeline API records the
new version and checks for a conflicting components edit.
"""

import argparse
import json
from copy import deepcopy
from http.client import HTTPConnection
from pathlib import Path


CANVAS_ID = "3be6fcd058ce11f1ab13b5606b24de97"
DSL_ROUTE = f"/api/v1/pipeline/agents/{CANVAS_ID}/dsl"
POLICY_HEADING = "## 身份信息输出约束"
COMMON_PROMPT_KEY = "extractor_common_prompt"


def consolidate_extractor_prompts(dsl: dict) -> tuple[dict, list[str]]:
    updated = deepcopy(dsl)
    components = {
        component_id: component["obj"]["params"]
        for component_id, component in updated["components"].items()
        if component["obj"]["component_name"] == "Extractor"
    }
    if len(components) != 10 or any(params.get("field_name") != "extracted_data_tks" for params in components.values()):
        raise ValueError("Extractor set differs from the expected MedLinkAI ExamReport canvas")

    nodes = updated["graph"]["nodes"]
    already_shared = COMMON_PROMPT_KEY in updated
    common_prompt = updated.get(COMMON_PROMPT_KEY)
    if already_shared and (not isinstance(common_prompt, str) or not common_prompt.strip()):
        raise ValueError("The existing Extractor common prompt must be a non-empty string")

    for component_id, params in sorted(components.items()):
        graph_forms = [node["data"]["form"] for node in nodes if node["id"] == component_id]
        original = params["sys_prompt"]
        if len(graph_forms) != 1 or graph_forms[0]["sys_prompt"] != original or not isinstance(original, str):
            raise ValueError(f"Extractor prompt and graph form differ for {component_id}")
        if already_shared:
            if POLICY_HEADING in original:
                raise ValueError(f"Shared policy is still duplicated in {component_id}")
            continue

        local_prompt, separator, suffix = original.partition(f"\n\n{POLICY_HEADING}")
        if not separator or not suffix.strip() or original.count(POLICY_HEADING) != 1:
            raise ValueError(f"Expected exactly one trailing identity policy in {component_id}")
        node_policy = POLICY_HEADING + suffix
        if common_prompt is None:
            common_prompt = node_policy
        if node_policy != common_prompt:
            raise ValueError(f"Identity policy differs for {component_id}")
        params["sys_prompt"] = local_prompt
        graph_forms[0]["sys_prompt"] = local_prompt

    if already_shared:
        return updated, []
    updated[COMMON_PROMPT_KEY] = common_prompt
    return updated, sorted(components)


def local_request(method: str, payload: dict | None = None) -> dict:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    connection = HTTPConnection("127.0.0.1", 8100, timeout=20)
    try:
        connection.request(method, DSL_ROUTE, body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Local pipeline API {method} returned HTTP {response.status}")
        return json.load(response)
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write the previewed change to localhost")
    parser.add_argument("--expected-revision", help="Full DSL revision printed by the preview")
    parser.add_argument("--backup", type=Path, help="An unused private path for the current DSL backup")
    args = parser.parse_args()
    if args.apply and (not args.expected_revision or not args.backup):
        parser.error("--apply requires --expected-revision and --backup")

    try:
        current = local_request("GET")
        if current.get("agent_id") != CANVAS_ID:
            raise ValueError("Local pipeline API returned an unexpected canvas")
        updated, changed = consolidate_extractor_prompts(current["dsl"])
        print(f"Revision: {current['hash_dsl']}")
        print(f"Changed Extractor prompts and matching graph forms: {', '.join(changed) or 'none'}")
        if not args.apply or not changed:
            return

        if current["hash_dsl"] != args.expected_revision:
            raise ValueError("Canvas changed after the preview; get a new preview")
        with args.backup.open("x", encoding="utf-8") as backup:
            json.dump(current["dsl"], backup, ensure_ascii=False, indent=2)
            backup.write("\n")

        result = local_request("POST", {
            "dsl": updated,
            "expected_hash": current["hash_components"],
            "change_summary": "Move the MedLinkAI identity policy into the Extractor common prompt",
        })
        verified = local_request("GET")
        if verified["dsl"] != updated or verified["local_version_id"] != result.get("version_id"):
            raise ValueError("Canvas write could not be verified; inspect the live DSL before retrying")
        print(f"Applied and verified version: {result['version_id']}")
    except (KeyError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
