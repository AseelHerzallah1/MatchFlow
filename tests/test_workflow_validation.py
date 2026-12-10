import json
import re
from pathlib import Path

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1]
    / "n8n"
    / "workflows"
    / "matchflow-market-intelligence.json"
)


def _load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_workflow_json_structure_and_connections_are_valid():
    wf = _load_workflow()
    nodes = wf["nodes"]
    connections = wf["connections"]

    assert wf["settings"]["executionOrder"] == "v1"
    assert len(nodes) >= 18

    node_ids = [n["id"] for n in nodes]
    node_names = [n["name"] for n in nodes]
    assert len(node_ids) == len(set(node_ids)), "Duplicate node IDs found"
    assert len(node_names) == len(set(node_names)), "Duplicate node names found"

    name_set = set(node_names)
    for src_name, conn_def in connections.items():
        assert src_name in name_set, f"Connection source '{src_name}' missing from nodes"
        for branch in conn_def.get("main", []):
            for edge in branch:
                assert edge["node"] in name_set, (
                    f"Connection target '{edge['node']}' from '{src_name}' missing from nodes"
                )

    sticky_notes = [n for n in nodes if n["type"] == "n8n-nodes-base.stickyNote"]
    assert len(sticky_notes) >= 4


def test_workflow_has_no_hardcoded_secrets():
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    # Ensure no real OpenAI, Notion, or Telegram bot token patterns exist
    assert not re.search(r"sk-[A-Za-z0-9]{20,}", raw)
    assert not re.search(r"(?:ntn_|secret_)[A-Za-z0-9]{20,}", raw)
    assert not re.search(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b", raw)


def test_workflow_reliability_and_notion_status_preservation():
    wf = _load_workflow()
    by_name = {n["name"]: n for n in wf["nodes"]}

    # Brain API call uses credentials, timeout, and avoids nested retries
    brain_node = by_name["MatchFlow Brain — Market Analysis"]
    assert brain_node["parameters"]["options"]["timeout"] >= 60000
    assert brain_node.get("retryOnFail") is False
    assert "httpHeaderAuth" in brain_node.get("credentials", {})
    assert brain_node.get("onError") == "continueErrorOutput"

    # Notion update must NEVER overwrite Status; Notion create must set Status = To Learn
    update_node = by_name["Notion: Update Skill (Keep Status)"]
    create_node = by_name["Notion: Create Skill (To Learn)"]
    assert "'Status'" not in update_node["parameters"]["jsonBody"]
    assert '"Status"' not in update_node["parameters"]["jsonBody"]
    assert "'Status': { select: { name: 'To Learn' } }" in create_node["parameters"]["jsonBody"]
    assert update_node["parameters"]["options"]["timeout"] <= 30000
    assert create_node["parameters"]["options"]["timeout"] <= 30000
    assert update_node.get("onError") == "continueRegularOutput"
    assert create_node.get("onError") == "continueRegularOutput"

    # Telegram nodes use telegramApi credentials
    for tg_name in ("Send Telegram Report", "Send Telegram Error Alert"):
        tg_node = by_name[tg_name]
        assert "telegramApi" in tg_node.get("credentials", {})
