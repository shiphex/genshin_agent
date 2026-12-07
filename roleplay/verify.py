"""Artifact, graph and source replay checks; this is not semantic acceptance."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path

from . import SCHEMA_VERSION
from .schema import canonical_json, read_jsonl, resolve_pointer, safe_relative, sha256_file


def validate_structure(nodes: list[dict], scenes: list[dict]) -> dict:
    """Validate the explicit flow tree, references and single ownership of nodes."""
    node_map = {}
    allowed_kinds = {"speech", "environment", "choice_option", "annotation"}
    allowed_statuses = {"resolved", "unresolved", "excluded"}
    for node in nodes:
        identity = node.get("node_id")
        if not isinstance(identity, str) or not identity:
            raise ValueError("node is missing node_id")
        if identity in node_map:
            raise ValueError(f"duplicate node ID: {identity}")
        if node.get("kind") not in allowed_kinds or node.get("status") not in allowed_statuses:
            raise ValueError(f"invalid node kind or status: {identity}")
        if not isinstance(node.get("text"), str):
            raise ValueError(f"invalid node text: {identity}")
        if node.get("speaker") is not None and not isinstance(node["speaker"], str):
            raise ValueError(f"invalid node speaker: {identity}")
        if node["status"] == "resolved" and node["kind"] in {"speech", "choice_option"} and not node.get("speaker"):
            raise ValueError(f"resolved speech lacks speaker: {identity}")
        node_map[identity] = node
    scenes_seen, choices_seen, options_seen, references = set(), set(), set(), Counter()

    def contained(source, enclosing):
        keys = ("raw_file", "json_pointer", "wikitext_sha256", "page_id", "page_title")
        if not isinstance(source, dict) or not isinstance(enclosing, dict):
            raise ValueError("missing source for scene containment")
        if any(source.get(k) != enclosing.get(k) for k in keys):
            raise ValueError("source belongs to another scene page")
        child, parent = source.get("span"), enclosing.get("span")
        if (not isinstance(child, list) or len(child) != 2 or not isinstance(parent, list) or len(parent) != 2
                or any(type(n) is not int for n in child + parent)):
            raise ValueError("invalid source span for containment")
        if not parent[0] <= child[0] <= child[1] <= parent[1]:
            raise ValueError("source span outside containing scene or choice")
        return child

    def reference(identity, scene_id, branch_path, enclosing, *, option=False):
        if not isinstance(identity, str) or identity not in node_map:
            raise ValueError(f"unknown node reference: {identity}")
        node = node_map[identity]
        if option and node["kind"] != "choice_option":
            raise ValueError(f"option reference is not a choice_option: {identity}")
        if node.get("scene_id") is not None and node["scene_id"] != scene_id:
            raise ValueError(f"node belongs to another scene: {identity}")
        contained(node.get("source"), enclosing)
        if "branch_path" in node and node["branch_path"] != list(branch_path):
            raise ValueError(f"branch path disagrees with flow: {identity}")
        references[identity] += 1
        if references[identity] > 1:
            raise ValueError(f"duplicate flow reference: {identity}")

    def walk(flow, scene_id, enclosing, branch_path=(), depth=0):
        if depth > 100 or not isinstance(flow, list):
            raise ValueError("invalid or excessively nested scene flow")
        previous_end = enclosing["span"][0]
        for entry in flow:
            if isinstance(entry, str):
                reference(entry, scene_id, branch_path, enclosing)
                start, end = node_map[entry]["source"]["span"]
                if start < previous_end:
                    raise ValueError("flow order disagrees with source order")
                previous_end = end
                continue
            if not isinstance(entry, dict):
                raise ValueError("invalid flow entry")
            choice_id = entry.get("choice_id")
            if not isinstance(choice_id, str) or not choice_id or choice_id in choices_seen:
                raise ValueError(f"invalid or duplicate choice ID: {choice_id}")
            choices_seen.add(choice_id)
            start, end = contained(entry.get("source"), enclosing)
            if start < previous_end:
                raise ValueError("choice flow order disagrees with source order")
            previous_end = end
            options = entry.get("options")
            if not isinstance(options, list) or not options:
                raise ValueError(f"choice has no options: {choice_id}")
            for option in options:
                if not isinstance(option, dict):
                    raise ValueError("invalid option")
                option_id = option.get("option_id")
                if not isinstance(option_id, str) or not option_id or option_id in options_seen:
                    raise ValueError(f"invalid or duplicate option ID: {option_id}")
                options_seen.add(option_id)
                path = (*branch_path, {"choice_id": choice_id, "option_id": option_id})
                condition = option.get("condition")
                traveler_condition = (isinstance(condition, dict) and set(condition) == {"traveler"}
                                      and condition["traveler"] in {"空", "荧"})
                if condition is not None and not traveler_condition:
                    raise ValueError("invalid option condition")
                if option.get("node_id") is None:
                    if not traveler_condition:
                        raise ValueError("option without node reference requires explicit traveler condition")
                else:
                    if traveler_condition:
                        raise ValueError("traveler condition must not manufacture an option utterance")
                    reference(option["node_id"], scene_id, path, entry["source"], option=True)
                response_source = option.get("response_source", entry["source"])
                contained(response_source, entry["source"])
                walk(option.get("flow"), scene_id, response_source, path, depth + 1)

    for scene in scenes:
        identity = scene.get("scene_id")
        if not isinstance(identity, str) or not identity or identity in scenes_seen:
            raise ValueError(f"invalid or duplicate scene ID: {identity}")
        if scene.get("status") not in allowed_statuses:
            raise ValueError(f"invalid scene status: {identity}")
        inherited = scene.get("inherited_branch_path", [])
        if (not isinstance(inherited, list)
                or any(not isinstance(part, dict) or set(part) != {"choice_id", "option_id"}
                       or not all(isinstance(value, str) and value for value in part.values())
                       for part in inherited)):
            raise ValueError("invalid inherited branch path")
        if inherited and scene["status"] == "resolved":
            raise ValueError("detached branch scene cannot be marked resolved")
        scenes_seen.add(identity)
        contained(scene.get("source"), scene.get("source"))
        walk(scene.get("flow"), identity, scene["source"], tuple(inherited))
    for identity, node in node_map.items():
        if node["status"] == "resolved" and not references[identity]:
            raise ValueError(f"orphan resolved node: {identity}")
    return {"nodes": len(node_map), "scenes": len(scenes_seen), "choice_groups": len(choices_seen),
            "choice_options": len(options_seen)}


def verify_dataset(dataset_dir: Path, raw_root: Path | None = None) -> dict:
    """Raise ValueError on mismatches; return counts only after all checks pass."""
    dataset_dir = Path(dataset_dir).resolve()
    manifest_path = dataset_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != SCHEMA_VERSION or manifest.get("kind") != "paimon_dialogue_dataset":
        raise ValueError("unsupported dataset manifest")
    if manifest.get("status") != "complete":
        raise ValueError("dataset is not complete")
    raw_root = Path(raw_root if raw_root is not None else manifest["raw_root"]).resolve()
    artifacts = manifest.get("artifacts")
    required = {"nodes.jsonl", "scenes.jsonl", "issues.jsonl", "pages.jsonl", "summary.json", "report.md"}
    if not isinstance(artifacts, dict) or not required.issubset(artifacts):
        raise ValueError("manifest is missing required artifact hashes")
    for name, expected in artifacts.items():
        path = safe_relative(dataset_dir, name)
        if not path.is_file() or sha256_file(path) != expected:
            raise ValueError(f"artifact hash mismatch: {name}")
    inputs = manifest.get("inputs")
    if not isinstance(inputs, dict) or not inputs:
        raise ValueError("manifest is missing input hashes")
    for name, expected in inputs.items():
        path = safe_relative(raw_root, name)
        if not path.is_file() or sha256_file(path) != expected:
            raise ValueError(f"input hash mismatch: {name}")
    source_files = manifest.get("source_files", {})
    for name, expected in source_files.items():
        archived = "source/" + name
        if artifacts.get(archived) != expected:
            raise ValueError(f"execution source hash mismatch: {name}")
    fingerprint = hashlib.sha256(canonical_json(source_files).encode("utf-8")).hexdigest()
    if fingerprint != manifest.get("source_fingerprint"):
        raise ValueError("execution source fingerprint mismatch")

    nodes = read_jsonl(dataset_dir / "nodes.jsonl")
    scenes = read_jsonl(dataset_dir / "scenes.jsonl")
    result = validate_structure(nodes, scenes)
    cache = {}

    def get_source(source):
        if not isinstance(source, dict):
            raise ValueError("missing source")
        name = source.get("raw_file")
        path = safe_relative(raw_root, name)
        if name not in inputs:
            raise ValueError(f"source not registered in inputs: {name}")
        key = (name, source.get("json_pointer"))
        if key not in cache:
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
                text = resolve_pointer(document, source["json_pointer"])
                if not isinstance(text, str):
                    raise ValueError("source Pointer does not identify text")
                page_pointer = source["json_pointer"].split("/revisions/", 1)[0]
                page = resolve_pointer(document, page_pointer)
                identity = (page.get("pageid"), page.get("title"))
            except (KeyError, IndexError, TypeError) as error:
                raise ValueError(f"invalid source Pointer: {name}") from error
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            cache[key] = text, digest, identity
        text, digest, identity = cache[key]
        if source.get("wikitext_sha256") != digest:
            raise ValueError(f"source wikitext hash mismatch: {name}")
        if (source.get("page_id"), source.get("page_title")) != identity:
            raise ValueError(f"source page identity mismatch: {name}")
        span = source.get("span")
        if not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span):
            raise ValueError("invalid source span")
        start, end = span
        if start < 0 or end < start or end > len(text):
            raise ValueError("source span outside text")
        return text[start:end]

    from .parser import render_fragment
    replayed = 0
    for node in nodes:
        fragment = get_source(node.get("source"))
        if node["status"] == "resolved":
            rendered = render_fragment(fragment, node["source"].get("display_rule"))
            if rendered.get("text") != node["text"]:
                raise ValueError(f"source text replay mismatch: {node['node_id']}")
            if rendered.get("speaker") != node.get("speaker"):
                raise ValueError(f"source speaker replay mismatch: {node['node_id']}")
            replayed += 1
    for scene in scenes:
        get_source(scene.get("source"))

        def verify_flow_sources(flow):
            for entry in flow:
                if isinstance(entry, dict):
                    get_source(entry.get("source"))
                    for option in entry["options"]:
                        if "response_source" in option:
                            get_source(option["response_source"])
                        verify_flow_sources(option["flow"])

        verify_flow_sources(scene["flow"])
    issues = read_jsonl(dataset_dir / "issues.jsonl")
    for issue in issues:
        if issue.get("source") is not None:
            get_source(issue["source"])
    summary = json.loads((dataset_dir / "summary.json").read_text(encoding="utf-8"))
    counts = summary.get("counts", {})
    pages = read_jsonl(dataset_dir / "pages.jsonl")
    expected_counts = {
        **{k: result[k] for k in ("nodes", "scenes", "choice_groups", "choice_options")},
        "candidate_pages": len(pages), "issues": len(issues),
        "paimon_nodes": sum(n.get("kind") == "speech" and n.get("speaker") == "派蒙" for n in nodes),
        "resolved_paimon_nodes": sum(n.get("kind") == "speech" and n.get("speaker") == "派蒙"
                                     and n["status"] == "resolved" for n in nodes),
    }
    if any(counts.get(key) != value for key, value in expected_counts.items()):
        raise ValueError("summary count mismatch")
    if summary.get("page_statuses") != dict(Counter(p["status"] for p in pages)):
        raise ValueError("summary page status mismatch")
    if "scene_statuses" in summary and summary["scene_statuses"] != dict(Counter(s["status"] for s in scenes)):
        raise ValueError("summary scene status mismatch")
    if ("node_quality_flags" in summary
            and summary["node_quality_flags"] != dict(Counter(flag for n in nodes for flag in n["quality_flags"]))):
        raise ValueError("summary node quality flag mismatch")
    return {**result, "source_replays": replayed, "input_files": len(inputs),
            "artifacts": len(artifacts), "status": "verified", "semantic_acceptance": "not_reviewed"}
