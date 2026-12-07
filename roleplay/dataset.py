"""Build immutable role dialogue artifacts from an explicitly frozen snapshot."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil

from . import SCHEMA_VERSION
from .schema import (
    FAMILIES, OUTPUT_ROOT, PROJECT_ROOT, allocate_output, canonical_json,
    sha256_file, stable_id, write_json, write_jsonl,
)


class _Inputs:
    def __init__(self, root: Path):
        self.root = root
        self.hashes: dict[str, str] = {}

    def read(self, path: Path):
        path = path.resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"input outside raw root: {path}")
        relative = path.relative_to(self.root).as_posix()
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if relative in self.hashes and self.hashes[relative] != digest:
            raise ValueError(f"input changed during build: {relative}")
        self.hashes[relative] = digest
        return json.loads(data.decode("utf-8"))

    def verify_unchanged(self):
        for name, expected in self.hashes.items():
            if sha256_file(self.root / name) != expected:
                raise ValueError(f"input changed during build: {name}")


def _escape(key: object) -> str:
    return str(key).replace("~", "~0").replace("/", "~1")


def _page_registry(reader: _Inputs):
    """Index original page identity; never infer it from display quest names."""
    records, by_title, by_id, by_file = [], defaultdict(list), defaultdict(list), {}
    for path in sorted((reader.root / "pages").glob("*.json")):
        document = reader.read(path)
        pages = document.get("query", {}).get("pages", {})
        if not isinstance(pages, dict):
            raise ValueError(f"invalid API pages collection: {path.name}")
        for key, value in pages.items():
            if not isinstance(value, dict):
                raise ValueError(f"invalid API page: {path.name}")
            title, identity = value.get("title"), value.get("pageid")
            if not isinstance(title, str):
                continue
            revision = (value.get("revisions") or [{}])[0]
            slots = revision.get("slots", {})
            main = slots.get("main", {})
            text = main.get("*")
            pointer = f"/query/pages/{_escape(key)}/revisions/0/slots/main/*"
            # This compatibility path is explicit and retains its actual Pointer.
            if text is None and isinstance(revision.get("*"), str):
                text = revision["*"]
                pointer = f"/query/pages/{_escape(key)}/revisions/0/*"
            raw_file = path.relative_to(reader.root).as_posix()
            record = {
                "page_id": identity, "page_title": title, "raw_file": raw_file,
                "json_pointer": pointer, "revision_id": revision.get("revid"),
                "namespace": value.get("ns"), "wikitext": text,
                "wikitext_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()
                if isinstance(text, str) else None,
                "api_missing": "missing" in value,
            }
            records.append(record)
            by_title[title].append(record)
            if identity is not None:
                by_id[str(identity)].append(record)
            by_file.setdefault(path.name, []).append(record)
    return records, by_title, by_id, by_file


def _paimon_rows(value):
    if isinstance(value, dict):
        return int(value.get("说话者") == "派蒙") + sum(_paimon_rows(v) for v in value.values())
    if isinstance(value, list):
        return sum(_paimon_rows(v) for v in value)
    return 0


def _discover_candidates(reader: _Inputs, registry):
    _, by_title, by_id, by_file = registry
    candidates = {}
    comparisons = Counter()

    def add(family, *, title=None, page_id=None, basename=None, origin=None, group=None):
        matches = by_id.get(str(page_id), []) if page_id is not None else []
        if not matches and basename:
            matches = by_file.get(basename, [])
        if not matches and title:
            matches = by_title.get(title, [])
        # Identical title with multiple identities is an unresolved mapping, not first-hit wins.
        if len(matches) == 1:
            original = matches[0]
            identity = original["page_id"]
            key = ("page", str(identity)) if identity is not None else ("file", original["raw_file"])
            effective_title = original["page_title"]
        else:
            original = None
            key = ("ambiguous" if matches else "missing", str(page_id) if page_id is not None else title or basename)
            effective_title = title or basename or str(page_id)
        candidate = candidates.setdefault(key, {
            "page_id": original["page_id"] if original else page_id,
            "page_title": effective_title, "families": set(), "origins": set(),
            "groups": set(), "original": original, "mapping_ambiguous": bool(len(matches) > 1),
        })
        candidate["families"].add(family)
        if origin:
            candidate["origins"].add(origin)
        if group:
            candidate["groups"].add(group)

    for family in FAMILIES:
        for path in sorted((reader.root / "parsed" / family).glob("*.json")):
            value = reader.read(path)
            if not isinstance(value, dict):
                raise ValueError(f"invalid parsed object: {path}")
            comparisons[family] += _paimon_rows(value)
            title = value.get("source_title") or value.get("任务名称")
            if not title:
                quest_title = value.get("任务标题")
                title = quest_title.get("中文") if isinstance(quest_title, dict) else quest_title
            if not isinstance(title, str):
                title = path.name.split("__", 1)[0]
            group = value.get("所属任务") or value.get("所属幕名称") or value.get("幕名称")
            add(family, title=title, page_id=value.get("page_id"), basename=path.name,
                origin=path.relative_to(reader.root).as_posix(), group=group if isinstance(group, str) else None)

    for name, family in (("archon_quests.json", "archon-quests"), ("character_quests.json", "character-quests")):
        path = reader.root / name
        if not path.exists():
            continue
        value = reader.read(path)
        for entry in value.get("index", []):
            if not isinstance(entry, dict):
                raise ValueError(f"invalid quest index row: {name}")
            group = entry.get("series_title") or entry.get("act_name") or entry.get("title")
            refs = entry.get("task_refs")
            if refs:
                for ref in refs:
                    add(family, title=ref.get("source_title"), page_id=ref.get("page_id"), origin=name, group=group)
            elif entry.get("tasks"):
                for title in entry["tasks"]:
                    add(family, title=title, origin=name, group=group)
            elif entry.get("title"):
                add(family, title=entry["title"], origin=name, group=group)

    category_family = {"传说任务": "character-quests", "部族纪闻": "character-quests", "活动事件": "event-quests"}
    for path in sorted((reader.root / "category_members").glob("*.json")):
        category = path.name.split("__", 1)[0]
        if category not in category_family:
            continue
        titles = reader.read(path)
        if not isinstance(titles, list) or not all(isinstance(t, str) for t in titles):
            raise ValueError(f"invalid category member list: {path.name}")
        for title in titles:
            add(category_family[category], title=title, origin=path.relative_to(reader.root).as_posix())

    ordered = sorted(candidates.values(), key=lambda c: (c["page_title"], str(c["page_id"])))
    return ordered, dict(comparisons)


def _choice_counts(flow):
    groups = options = 0
    for entry in flow:
        if isinstance(entry, dict):
            groups += 1
            options += len(entry.get("options", []))
            for option in entry.get("options", []):
                g, o = _choice_counts(option.get("flow", []))
                groups += g
                options += o
    return groups, options


def _metadata_only(text: str) -> bool:
    """Recognize a known series wrapper only when it is the complete page body."""
    from .markup import MarkupError, parse_template
    first = re.match(r"(?:\s|<!--[\s\S]*?-->)*", text).end()
    try:
        template = parse_template(text, first)
    except MarkupError:
        return False
    if template.name not in {"系列任务", "多重系列任务"}:
        return False
    if any("内容" in p.key or "剧情" in p.key for p in template.params):
        return False
    if re.search(r"派蒙\s*[:：]|人物对话|剧情选项", text[first:template.end]):
        return False
    remaining = re.sub(r"<!--[\s\S]*?-->|\[\[(?:分类|Category):[^\]]*\]\]", "", text[template.end:], flags=re.I)
    return not remaining.strip()


def _write_report(output: Path, summary: dict):
    counts = summary["counts"]
    lines = ["# 派蒙角色台词构建报告", "", "本报告是冻结快照的结构提取结果，不代表人工语义验收或角色扮演效果。", "",
             "| 项目 | 数量 |", "| --- | ---: |"]
    for key, label in (
        ("candidate_pages", "候选页面（含缺页和未决映射）"),
        ("source_pages", "已定位原页"), ("nodes", "已保存来源节点"),
        ("scenes", "场景"), ("paimon_nodes", "已提取派蒙台词节点"),
        ("resolved_paimon_nodes", "结构可用派蒙节点（非人工验收）"),
        ("choice_groups", "选择组"), ("choice_options", "选项"), ("issues", "问题记录"),
    ):
        lines.append(f"| {label} | {counts[key]} |")
    lines.extend(["", "## 页面状态", "", "| 状态 | 页面数 |", "| --- | ---: |"])
    lines.extend(f"| {key} | {count} |" for key, count in sorted(summary["page_statuses"].items()))
    lines.extend(["", "## 问题分类", "", "| 原因 | 记录数 |", "| --- | ---: |"])
    lines.extend(f"| {key} | {count} |" for key, count in sorted(summary["issue_reasons"].items()))
    lines.extend(["", "## 节点质量标记", "", "同一节点可有多个标记；已拆分的边界与未知结构分列，不等于全部需要修复。", "",
                  "| 标记 | 节点数 |", "| --- | ---: |"])
    lines.extend(f"| {key} | {count} |" for key, count in sorted(summary["node_quality_flags"].items()))
    lines.extend(["", "## 场景状态", "", "| 状态 | 场景数 |", "| --- | ---: |"])
    lines.extend(f"| {key} | {count} |" for key, count in sorted(summary["scene_statuses"].items()))
    lines.extend(["", "## 统计边界", "",
                  "候选页来自三个任务类别的 parsed、冻结任务索引与相关分类成员，按原页面身份合并。缺页、元信息页与未解决结构均保留在候选分母中；这不是整款游戏的覆盖率。",
                  "", f"parsed 精确说话者为派蒙的对照行数：{sum(summary['parsed_comparison_paimon_rows'].values())}。该展平数据不作为原页提取正确性或完整性的标准。",
                  "", "正文按来源节点存储；同文异处保留，文本重复组只供后续抽样和划分使用。训练读取产生的分支访问覆盖应另行统计。",
                  "", "inputs 清单记录全部实际读取文件的 SHA-256，构建结束前再次核对未变；source 保存实际执行代码副本。校验通过不证明 WikiText 中没有尚未识别的台词。", ""])
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")


def build_dataset(raw_root: Path, output_dir: Path | None = None) -> dict:
    """Build a new run; on failure retain a failed manifest and any partial output."""
    raw_root = Path(raw_root).resolve()
    if not raw_root.is_dir() or not (raw_root / "pages").is_dir():
        raise ValueError("raw root must contain a pages directory")
    output = allocate_output(OUTPUT_ROOT / "paimon", output_dir, protected=(raw_root, PROJECT_ROOT / "data/raw"))
    reader = _Inputs(raw_root)
    manifest = {
        "schema_version": SCHEMA_VERSION, "kind": "paimon_dialogue_dataset", "status": "building",
        "created_at": datetime.now(timezone.utc).isoformat(), "raw_root": str(raw_root),
        "parameters": {"families": list(FAMILIES), "target_speaker": "派蒙"},
        "inputs": reader.hashes, "artifacts": {}, "source_files": {},
    }
    write_json(output / "manifest.json", manifest)
    try:
        # Imported lazily so the reader can be used without loading a parser at import time.
        from .parser import parse_page
        from .verify import validate_structure

        registry = _page_registry(reader)
        candidates, comparisons = _discover_candidates(reader, registry)
        nodes, scenes, issues, pages = [], [], [], []
        for candidate in candidates:
            original = candidate["original"]
            families = sorted(candidate["families"])
            record = {k: candidate[k] for k in ("page_id", "page_title")}
            record.update(families=families, origins=sorted(candidate["origins"]), groups=sorted(candidate["groups"]))
            if original:
                record.update(raw_file=original["raw_file"], namespace=original["namespace"])
            if candidate["mapping_ambiguous"]:
                record["status"] = "ambiguous_page"
            elif not original or original["api_missing"]:
                record["status"] = "missing_page"
            elif len(families) != 1:
                record["status"] = "family_conflict"
            elif not isinstance(original["wikitext"], str):
                record["status"] = "missing_wikitext"
            elif original["namespace"] not in (None, 0):
                record["status"] = "index_or_metadata"
            elif _metadata_only(original["wikitext"]):
                record["status"] = "index_or_metadata"
            else:
                page = {k: v for k, v in original.items() if k not in ("wikitext", "namespace", "api_missing")}
                page["family"] = families[0]
                result = parse_page(original["wikitext"], page)
                page_nodes = result["nodes"]
                page_scenes = result["scenes"]
                page_issues = result["issues"]
                paimon = [n for n in page_nodes if n.get("speaker") == "派蒙" and n.get("kind") == "speech"]
                record.update(node_count=len(page_nodes), scene_count=len(page_scenes), paimon_nodes=len(paimon),
                              issue_count=len(page_issues))
                record["status"] = "parsed" if paimon else "no_paimon" if page_nodes else "no_dialogue"
                for scene in page_scenes:
                    scene["task_id"] = stable_id("task", original["page_id"], original["raw_file"])
                    scene["group_refs"] = record["groups"]
                nodes.extend(page_nodes)
                scenes.extend(page_scenes)
                issues.extend(page_issues)
            if record["status"] in {"missing_page", "ambiguous_page", "family_conflict", "missing_wikitext"}:
                issues.append({"reason": record["status"], "page_id": record["page_id"],
                               "page_title": record["page_title"], "origins": record["origins"]})
            pages.append(record)

        for node in nodes:
            node["text_group"] = stable_id("text", node.get("kind"), node.get("speaker"), node.get("text"))
        validate_structure(nodes, scenes)
        choices = [_choice_counts(scene["flow"]) for scene in scenes]
        paimon = [n for n in nodes if n.get("speaker") == "派蒙" and n.get("kind") == "speech"]
        counts = {
            "candidate_pages": len(pages), "source_pages": sum(bool(p.get("raw_file")) for p in pages),
            "nodes": len(nodes), "scenes": len(scenes), "paimon_nodes": len(paimon),
            "resolved_paimon_nodes": sum(n["status"] == "resolved" for n in paimon),
            "choice_groups": sum(c[0] for c in choices), "choice_options": sum(c[1] for c in choices),
            "issues": len(issues), "unique_text_groups": len({n["text_group"] for n in nodes}),
        }
        summary = {
            "schema_version": SCHEMA_VERSION, "counts": counts,
            "page_statuses": dict(Counter(p["status"] for p in pages)),
            "issue_reasons": dict(Counter(i["reason"] for i in issues)),
            "node_statuses": dict(Counter(n["status"] for n in nodes)),
            "node_quality_flags": dict(sorted(Counter(flag for n in nodes for flag in n["quality_flags"]).items())),
            "scene_statuses": dict(Counter(s["status"] for s in scenes)),
            "parsed_comparison_paimon_rows": comparisons, "inputs_unchanged": True,
            "semantic_acceptance": "not_reviewed", "training_split": None,
        }
        for name, rows in (("nodes", nodes), ("scenes", scenes), ("issues", issues), ("pages", pages)):
            write_jsonl(output / f"{name}.jsonl", rows)
        write_json(output / "summary.json", summary)
        _write_report(output, summary)
        for source in sorted(Path(__file__).resolve().parent.glob("*.py")):
            name = source.relative_to(PROJECT_ROOT).as_posix()
            destination = output / "source" / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            manifest["source_files"][name] = sha256_file(source)
        reader.verify_unchanged()
        manifest["source_fingerprint"] = hashlib.sha256(canonical_json(manifest["source_files"]).encode("utf-8")).hexdigest()
        manifest["inputs"] = dict(sorted(reader.hashes.items()))
        manifest["artifacts"] = {path.relative_to(output).as_posix(): sha256_file(path)
                                 for path in sorted(output.rglob("*")) if path.is_file() and path.name != "manifest.json"}
        manifest["status"] = "complete"
        write_json(output / "manifest.json", manifest)
        # Full source replay is part of build acceptance, not only a separately invoked check.
        from .verify import verify_dataset
        verify_dataset(output, raw_root)
        return {"output_dir": str(output), "summary": summary}
    except BaseException as error:
        manifest["status"] = "failed"
        manifest["error"] = {"type": type(error).__name__, "message": str(error)}
        manifest["inputs"] = dict(sorted(reader.hashes.items()))
        write_json(output / "manifest.json", manifest)
        raise
