"""Build causal, speaker-selective character-span previews, without a tokenizer."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import shutil

from . import SCHEMA_VERSION
from .schema import (
    OUTPUT_ROOT, PROJECT_ROOT, allocate_output, canonical_json, read_jsonl, sha256_file,
    stable_id, write_json, write_jsonl,
)

SYSTEM_PROMPT = "你是派蒙。请依据当前情境和对话，以派蒙的身份自然回应。"


def _select_path(flow: list, scene_id: str, seed: int, traveler: str, branch: tuple = ()) -> tuple[list, list]:
    selected, choices = [], []
    for item in flow:
        if isinstance(item, str):
            selected.append((item, branch))
            continue
        # Structural boundaries also split utterance groups when a condition's
        # chosen branch has no spoken option and no dialogue of its own.
        selected.append((None, branch))
        options = [option for option in item["options"]
                   if option.get("condition") is None or option["condition"] == {"traveler": traveler}]
        if not options:
            raise ValueError("no_matching_traveler_condition")
        key = canonical_json((seed, scene_id, item["choice_id"]))
        index = int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % len(options)
        option = options[index]
        path = branch + ((item["choice_id"], option["option_id"]),)
        if option.get("node_id"):
            selected.append((option["node_id"], path))
        choices.append({"choice_id": item["choice_id"], "option_id": option["option_id"]})
        nested, nested_choices = _select_path(option.get("flow", []), scene_id, seed, traveler, path)
        selected.extend(nested)
        choices.extend(nested_choices)
        selected.append((None, branch))
    return selected, choices


def _all_options(flow: list) -> set:
    found = set()
    for item in flow:
        if isinstance(item, dict):
            for option in item["options"]:
                found.add((item["choice_id"], option["option_id"]))
                found.update(_all_options(option.get("flow", [])))
    return found


def _groups(selected: list, nodes: dict) -> tuple[list, dict | None]:
    groups = []
    barrier = None
    merge_allowed = False
    for node_id, branch in selected:
        if node_id is None:
            merge_allowed = False
            continue
        node = nodes[node_id]
        if (node.get("status") != "resolved" or node.get("kind") == "annotation"
                or "private_or_offstage" in node.get("quality_flags", [])
                or node.get("source_kind") != "wiki_excerpt"):
            barrier = {"node_id": node_id, "reason": "context_barrier", "flags": node.get("quality_flags", [])}
            break
        if node["kind"] not in ("speech", "choice_option", "environment"):
            raise ValueError(f"unsupported resolved node kind: {node['kind']}")
        if not node.get("text", "").strip():
            barrier = {"node_id": node_id, "reason": "empty_context_node"}
            break
        can_merge = (merge_allowed and groups and node["kind"] == "speech"
                     and groups[-1]["kind"] == "speech"
                     and groups[-1]["speaker"] == node.get("speaker")
                     and groups[-1]["branch"] == branch
                     and groups[-1]["block_id"] == node.get("block_id"))
        if can_merge:
            groups[-1]["node_ids"].append(node_id)
            groups[-1]["parts"].append(node["text"])
        else:
            groups.append({"node_ids": [node_id], "kind": node["kind"],
                           "speaker": node.get("speaker"), "parts": [node["text"]],
                           "branch": branch, "block_id": node.get("block_id")})
        merge_allowed = True
    return groups, barrier


def _render(groups: list, target_indexes: set[int]) -> dict:
    text = f"系统：{SYSTEM_PROMPT}\n"
    segments = [{"kind": "system", "speaker": None, "node_ids": [],
                 "text_span": [3, 3 + len(SYSTEM_PROMPT)], "supervise": False}]
    spans = []
    for index, group in enumerate(groups):
        prefix = "环境：" if group["kind"] == "environment" else f"{group['speaker']}："
        text += prefix
        body_start = len(text)
        for part_index, (node_id, part) in enumerate(zip(group["node_ids"], group["parts"])):
            if part_index:
                text += "\n"
            start = len(text)
            text += part
            if index in target_indexes:
                spans.append({"start": start, "end": len(text), "node_id": node_id})
        segments.append({"kind": group["kind"], "speaker": group["speaker"],
                         "node_ids": group["node_ids"], "text_span": [body_start, len(text)],
                         "supervise": index in target_indexes})
        text += "\n"
    return {"text": text, "segments": segments, "supervised_spans": spans}


def _context_start(groups: list, target_index: int, turns: int) -> int:
    if turns == 0:
        return target_index
    previous = [i for i in range(target_index) if groups[i]["kind"] in ("speech", "choice_option")]
    return previous[-turns] if len(previous) > turns else 0


def _fit_start(groups: list, start: int, end: int, max_chars: int | None) -> int | None:
    if max_chars is None:
        return start
    while start <= end:
        if len(_render(groups[start:end + 1], set())["text"]) <= max_chars:
            return start
        start += 1
    return None


def _scene_windows(groups: list, mode: str, context_turns: int, max_chars: int | None) -> tuple[list, list]:
    targets = [i for i, group in enumerate(groups) if group["kind"] == "speech" and group["speaker"] == "派蒙"]
    windows, omitted = [], []
    if mode == "single-turn":
        for target in targets:
            start = _fit_start(groups, _context_start(groups, target, context_turns), target, max_chars)
            if start is None:
                omitted.append({"reason": "target_exceeds_character_budget", "node_ids": groups[target]["node_ids"]})
            else:
                windows.append((start, target, {target}))
        return windows, omitted
    start, active_targets = 0, set()
    for target in targets:
        if max_chars is None or len(_render(groups[start:target + 1], set())["text"]) <= max_chars:
            active_targets.add(target)
            continue
        if active_targets:
            windows.append((start, max(active_targets), active_targets))
        start = _fit_start(groups, _context_start(groups, target, context_turns), target, max_chars)
        if start is None:
            omitted.append({"reason": "target_exceeds_character_budget", "node_ids": groups[target]["node_ids"]})
            start, active_targets = target + 1, set()
        else:
            active_targets = {target}
    if active_targets:
        windows.append((start, max(active_targets), active_targets))
    return windows, omitted


def make_examples(nodes: list[dict], scenes: list[dict], *, mode: str = "scene", seed: int = 0,
                  context_turns: int = 3, max_chars: int | None = None,
                  traveler: str = "空") -> tuple[list[dict], dict]:
    """Pure projection of a verified source graph; character indices are not token labels."""
    if mode not in ("scene", "single-turn"):
        raise ValueError("mode must be scene or single-turn")
    if traveler not in ("空", "荧"):
        raise ValueError("traveler must be 空 or 荧")
    if isinstance(context_turns, bool) or not isinstance(context_turns, int) or context_turns < 0:
        raise ValueError("context-turns must be a nonnegative integer")
    if max_chars is not None and (isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0):
        raise ValueError("max-chars must be a positive integer")
    node_map = {node["node_id"]: node for node in nodes}
    if len(node_map) != len(nodes):
        raise ValueError("duplicate node IDs")
    examples, omissions = [], []
    supervised_nodes, all_options, selected_options, input_nodes = set(), set(), set(), []
    selected_scene_count = 0
    for scene in scenes:
        all_options.update(_all_options(scene["flow"]))
        if (scene.get("status") != "resolved" or set(scene.get("quality_flags", [])) & {
                "private_or_offstage", "condition_requires_review", "conditional_optional_dialogue"}):
            omissions.append({"scene_id": scene["scene_id"], "reason": "unresolved_scene"})
            continue
        try:
            selected, choices = _select_path(scene["flow"], scene["scene_id"], seed, traveler)
        except ValueError as error:
            if str(error) != "no_matching_traveler_condition":
                raise
            omissions.append({"scene_id": scene["scene_id"], "reason": str(error)})
            continue
        groups, barrier = _groups(selected, node_map)
        if barrier:
            omissions.append({"scene_id": scene["scene_id"], **barrier})
        windows, oversized = _scene_windows(groups, mode, context_turns, max_chars)
        target_groups = [group for group in groups if group["kind"] == "speech" and group["speaker"] == "派蒙"]
        expected_nodes = Counter(node_id for group in target_groups for node_id in group["node_ids"])
        oversized_groups = {tuple(group["node_ids"]): group for group in target_groups}
        omitted_nodes = Counter()
        for omission in oversized:
            group = oversized_groups.get(tuple(omission.get("node_ids", [])))
            if (omission.get("reason") != "target_exceeds_character_budget" or group is None
                    or max_chars is None):
                raise ValueError("invalid oversized target omission")
            minimum_chars = (len(f"系统：{SYSTEM_PROMPT}\n派蒙：\n")
                             + sum(len(node_map[identity]["text"]) for identity in group["node_ids"])
                             + len(group["node_ids"]) - 1)
            if minimum_chars <= max_chars:
                raise ValueError("invalid oversized target omission")
            omitted_nodes.update(group["node_ids"])
        if any(count > expected_nodes[node_id] for node_id, count in omitted_nodes.items()):
            raise ValueError("duplicate oversized target omission")
        expected_nodes.subtract(omitted_nodes)
        expected_nodes = +expected_nodes
        actual_nodes = Counter()
        omissions.extend({"scene_id": scene["scene_id"], **row} for row in oversized)
        selected_scene_count += 1
        for start, end, targets in windows:
            target_node_ids = {node_id for index in targets for node_id in groups[index]["node_ids"]}
            if target_node_ids & supervised_nodes:
                raise ValueError("source target occurs more than once in preview supervision")
            rendered = _render(groups[start:end + 1], {index - start for index in targets})
            window_branches = {pair for group in groups[start:end + 1] for pair in group["branch"]}
            effective_choices = [choice for choice in choices
                                 if (choice["choice_id"], choice["option_id"]) in window_branches]
            selected_options.update((choice["choice_id"], choice["option_id"]) for choice in effective_choices)
            context_speech_count = sum(group["kind"] in ("speech", "choice_option") for group in groups[start:min(targets)])
            example = {
                "schema_version": SCHEMA_VERSION, "example_id": stable_id("preview", scene["scene_id"], mode, seed, start, end, sorted(target_node_ids)),
                "scene_id": scene["scene_id"], "page_id": scene.get("page_id"),
                "family": scene.get("family"), "mode": mode, "mask_level": "character_spans",
                "seed": seed, "traveler": traveler, "selected_options": effective_choices,
                "quality_flags": ["insufficient_prior_dialogue"] if context_speech_count == 0 else [],
                **rendered,
            }
            validate_example(example, node_map, expected_target_node_ids=target_node_ids)
            examples.append(example)
            actual_targets = [span["node_id"] for span in example["supervised_spans"]]
            actual_nodes.update(actual_targets)
            supervised_nodes.update(actual_targets)
            input_nodes.extend(node_id for segment in rendered["segments"] for node_id in segment["node_ids"])
        if actual_nodes != expected_nodes:
            raise ValueError("incomplete scene supervision target coverage")
    summary = {
        "schema_version": SCHEMA_VERSION, "mode": mode, "seed": seed, "traveler": traveler,
        "mask_level": "character_spans", "context_turns": context_turns, "max_chars": max_chars,
        "dataset_scene_count": len(scenes), "selected_scene_count": selected_scene_count,
        "example_count": len(examples), "supervised_node_count": len(supervised_nodes),
        "supervised_character_count": sum(span["end"] - span["start"] for row in examples for span in row["supervised_spans"]),
        "option_count": len(all_options), "selected_option_count": len(selected_options),
        "unvisited_option_count": len(all_options - selected_options),
        "input_node_occurrences": len(input_nodes), "unique_input_nodes": len(set(input_nodes)),
        "omission_counts": dict(sorted(Counter(row["reason"] for row in omissions).items())),
        "barrier_flag_counts": dict(sorted(Counter(flag for row in omissions if row["reason"] == "context_barrier"
                                                   for flag in row.get("flags", [])).items())),
        "omissions": omissions,
        "limitations": ["character spans, not token labels", "no tokenizer or causal model execution", "sampled paths are not exhaustive branch coverage"],
    }
    return examples, summary


def validate_example(example: dict, nodes: dict, *, expected_target_node_ids: set[str] | None = None) -> None:
    """Check segment positions and exact supervision; external targets also prove completeness."""
    text = example["text"]
    system = f"系统：{SYSTEM_PROMPT}\n"
    segments = example["segments"]
    for segment in segments:
        span = segment.get("text_span")
        if (not isinstance(span, list) or len(span) != 2 or any(type(offset) is not int for offset in span)
                or type(segment.get("supervise")) is not bool):
            raise ValueError("invalid segment span or supervision flag")
    expected_system = {"kind": "system", "speaker": None, "node_ids": [],
                       "text_span": [3, 3 + len(SYSTEM_PROMPT)], "supervise": False}
    if not segments or segments[0] != expected_system or not text.startswith(system):
        raise ValueError("incorrect system segment")
    cursor = len(system)
    expected_spans = []
    input_nodes = set()
    for segment in segments[1:]:
        kind, speaker = segment["kind"], segment["speaker"]
        identities = segment["node_ids"]
        if kind not in {"speech", "choice_option", "environment"} or not identities:
            raise ValueError("invalid input segment")
        if segment["supervise"] and (kind != "speech" or speaker != "派蒙"):
            raise ValueError("supervision includes non-target segment")
        prefix = "环境：" if kind == "environment" else f"{speaker}："
        if text[cursor:cursor + len(prefix)] != prefix:
            raise ValueError("incorrect segment speaker prefix")
        cursor += len(prefix)
        body_start = cursor
        for index, identity in enumerate(identities):
            node = nodes.get(identity)
            if (node is None or node["node_id"] != identity or node["kind"] != kind
                    or node.get("speaker") != speaker or node["status"] != "resolved"
                    or node.get("source_kind") != "wiki_excerpt" or not node["text"].strip()
                    or "private_or_offstage" in node.get("quality_flags", [])):
                raise ValueError("invalid source node in segment")
            if identity in input_nodes:
                raise ValueError("duplicate source node in segments")
            input_nodes.add(identity)
            if index:
                if text[cursor:cursor + 1] != "\n":
                    raise ValueError("incorrect segment body separator")
                cursor += 1
            start, end = cursor, cursor + len(node["text"])
            if text[start:end] != node["text"]:
                raise ValueError("incorrect segment source body")
            if segment["supervise"]:
                expected_spans.append((identity, start, end))
            cursor = end
        if segment["text_span"] != [body_start, cursor] or text[cursor:cursor + 1] != "\n":
            raise ValueError("incorrect segment character span")
        cursor += 1
    if cursor != len(text):
        raise ValueError("text outside declared segments")

    previous_end = 0
    seen = set()
    actual_spans = []
    for span in example["supervised_spans"]:
        node = nodes.get(span["node_id"])
        if (node is None or node["kind"] != "speech" or node["speaker"] != "派蒙" or node["status"] != "resolved"
                or node.get("source_kind") != "wiki_excerpt"):
            raise ValueError("supervision includes non-target content")
        start, end = span["start"], span["end"]
        if (type(start) is not int or type(end) is not int
                or not (0 <= previous_end <= start < end <= len(text)) or text[start:end] != node["text"]):
            raise ValueError("incorrect supervision character span")
        if node["node_id"] in seen:
            raise ValueError("duplicate supervised source node")
        seen.add(node["node_id"])
        actual_spans.append((span["node_id"], start, end))
        previous_end = end
    if actual_spans != expected_spans:
        raise ValueError("supervision spans do not match target segment positions")
    if expected_target_node_ids is not None and seen != expected_target_node_ids:
        raise ValueError("incomplete supervision target coverage")


def preview_dataset(dataset_dir: Path, *, mode: str = "scene", seed: int = 0, context_turns: int = 3,
                    max_chars: int | None = None, output_dir: Path | None = None,
                    raw_root: Path | None = None, traveler: str = "空") -> dict:
    from .verify import verify_dataset
    dataset_dir = Path(dataset_dir).resolve()
    verification = verify_dataset(dataset_dir, raw_root=raw_root)
    nodes = read_jsonl(dataset_dir / "nodes.jsonl")
    scenes = read_jsonl(dataset_dir / "scenes.jsonl")
    examples, summary = make_examples(nodes, scenes, mode=mode, seed=seed, context_turns=context_turns,
                                      max_chars=max_chars, traveler=traveler)
    dataset_manifest = json.loads((dataset_dir / "manifest.json").read_text(encoding="utf-8"))
    protected = [dataset_dir, PROJECT_ROOT / "data/raw"]
    source_root = raw_root or dataset_manifest.get("raw_root")
    if source_root:
        protected.append(Path(source_root))
    output = allocate_output(OUTPUT_ROOT / "preview", output_dir, protected=tuple(protected))
    manifest = {
        "schema_version": SCHEMA_VERSION, "status": "building", "kind": "training_preview",
        "dataset_dir": str(dataset_dir), "dataset_manifest_sha256": sha256_file(dataset_dir / "manifest.json"),
        "parameters": {"mode": mode, "seed": seed, "context_turns": context_turns,
                       "max_chars": max_chars, "traveler": traveler},
        "source_verification": verification,
    }
    write_json(output / "manifest.json", manifest)
    try:
        _write_preview(output, examples, summary, manifest)
    except BaseException as error:
        manifest.update(status="failed", error={"type": type(error).__name__, "message": str(error)})
        write_json(output / "manifest.json", manifest)
        raise
    return {"output_dir": str(output), **{key: value for key, value in summary.items() if key != "omissions"}}


def _write_preview(output: Path, examples: list, summary: dict, manifest: dict) -> None:
    write_jsonl(output / "examples.jsonl", examples)
    write_json(output / "summary.json", summary)
    report = ["# 派蒙训练预览", "", "仅为字符级监督范围预览；未运行 tokenizer、模型或 LoRA 训练。", "",
              "| 项目 | 数量 |", "| --- | ---: |"]
    for key in ("dataset_scene_count", "selected_scene_count", "example_count", "supervised_node_count",
                "supervised_character_count", "option_count", "selected_option_count", "unvisited_option_count",
                "input_node_occurrences", "unique_input_nodes"):
        report.append(f"| {key} | {summary[key]} |")
    report += ["", "## 路径阻断标记", "", "计数以本次采样路径遇到的首个屏障为准，不代表整库缺口总量。", "",
               "| 标记 | 次数 |", "| --- | ---: |"]
    report += [f"| {key} | {value} |" for key, value in summary["barrier_flag_counts"].items()]
    report += ["", "## 样例", "", "监督范围见 examples.jsonl；下列文本不添加监督标记，以免混入输入。", ""]
    for row in examples[:5]:
        report += [f"### {row['example_id']}", "", "```text", row["text"].rstrip(), "```", ""]
    (output / "report.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    source_files = {}
    for path in sorted(Path(__file__).parent.glob("*.py")):
        relative = path.relative_to(PROJECT_ROOT)
        archived = output / "source" / relative
        archived.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, archived)
        source_files[relative.as_posix()] = sha256_file(archived)
    manifest.update(
        status="complete", source_files=source_files,
        source_fingerprint=hashlib.sha256(canonical_json(source_files).encode("utf-8")).hexdigest(),
        artifacts={path.relative_to(output).as_posix(): sha256_file(path)
                   for path in sorted(output.rglob("*")) if path.is_file() and path.name != "manifest.json"},
    )
    write_json(output / "manifest.json", manifest)
