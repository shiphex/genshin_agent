"""Observable build/verification contracts using synthetic frozen pages only."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from roleplay.dataset import build_dataset
from roleplay.verify import verify_dataset
from roleplay.schema import read_jsonl, sha256_file, write_json, write_jsonl


class DatasetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.raw = self.base / "raw"
        (self.raw / "pages").mkdir(parents=True)
        (self.raw / "parsed/archon-quests").mkdir(parents=True)
        self.text = (
            "{{任务|任务名称=合成任务}}\n==任务剧情==\n===街边===\n"
            "*旅行者：去哪里？\n*派蒙：去吃饭吧！\n"
            "{{剧情选项|选项1=好的。|剧情1=派蒙：太好啦！"
            "|选项2=等等。|剧情2=派蒙：那就等一会儿。}}\n"
            "*派蒙：我们出发吧。\n"
        )
        self.page_file = self.add_page("合成任务", 12, self.text, parsed=True)

    def add_page(self, title, page_id, text, *, parsed=False):
        name = f"{title}__{page_id}.json"
        path = self.raw / "pages" / name
        write_json(path, {"query": {"pages": {str(page_id): {
            "pageid": page_id, "ns": 0, "title": title,
            "revisions": [{"slots": {"main": {"*": text}}}]
        }}}})
        if parsed:
            write_json(self.raw / "parsed/archon-quests" / name, {
                "任务标题": {"中文": title},
                "对话": [{"说话者": "派蒙", "内容": "去吃饭吧！", "类型": "character"}]
            })
        return path

    def build(self, name="out"):
        return build_dataset(self.raw, self.base / name)

    def rehash(self, directory, *names):
        path = directory / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for name in names:
            manifest["artifacts"][name] = sha256_file(directory / name)
        write_json(path, manifest)

    def test_build_verify_and_input_preservation(self):
        before = sha256_file(self.page_file)
        result = self.build()
        out = Path(result["output_dir"])
        verified = verify_dataset(out)
        self.assertEqual(sha256_file(self.page_file), before)
        self.assertGreater(verified["nodes"], 0)
        self.assertTrue(read_jsonl(out / "scenes.jsonl"))
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "complete")
        self.assertIn("pages/合成任务__12.json", manifest["inputs"])
        self.assertTrue(any(name.startswith("source/") for name in manifest["artifacts"]))

    def test_same_input_produces_same_nodes_and_scene_ids(self):
        first = Path(self.build("one")["output_dir"])
        second = Path(self.build("two")["output_dir"])
        self.assertEqual((first / "nodes.jsonl").read_bytes(), (second / "nodes.jsonl").read_bytes())
        self.assertEqual((first / "scenes.jsonl").read_bytes(), (second / "scenes.jsonl").read_bytes())

    def test_existing_output_is_never_overwritten(self):
        self.build()
        before = (self.base / "out/manifest.json").read_bytes()
        with self.assertRaises((ValueError, FileExistsError)):
            self.build()
        self.assertEqual((self.base / "out/manifest.json").read_bytes(), before)

    def test_output_must_not_overlap_raw(self):
        for out in (self.raw / "derived", self.raw, self.base):
            with self.subTest(out=out), self.assertRaises(ValueError):
                build_dataset(self.raw, out)
        self.assertFalse((self.raw / "derived").exists())

    def test_current_raw_mismatch_is_rejected(self):
        out = Path(self.build()["output_dir"])
        self.page_file.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "input|hash|source"):
            verify_dataset(out)

    def test_artifact_tampering_is_rejected(self):
        out = Path(self.build()["output_dir"])
        with (out / "nodes.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
        with self.assertRaisesRegex(ValueError, "artifact|hash"):
            verify_dataset(out)

    def test_quality_summary_does_not_hide_recorded_flags(self):
        out = Path(self.build()["output_dir"])
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        summary["node_quality_flags"]["unrecorded_flag"] = 500
        write_json(out / "summary.json", summary)
        self.rehash(out, "summary.json")
        with self.assertRaisesRegex(ValueError, "quality flag"):
            verify_dataset(out)

    def test_duplicate_node_ids_rejected_beyond_hash_check(self):
        out = Path(self.build()["output_dir"])
        rows = read_jsonl(out / "nodes.jsonl")
        write_jsonl(out / "nodes.jsonl", rows + rows[:1])
        self.rehash(out, "nodes.jsonl")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_dataset(out)

    def test_missing_flow_reference_is_rejected(self):
        out = Path(self.build()["output_dir"])
        scenes = read_jsonl(out / "scenes.jsonl")
        scenes[0]["flow"].append("missing-node")
        write_jsonl(out / "scenes.jsonl", scenes)
        self.rehash(out, "scenes.jsonl")
        with self.assertRaisesRegex(ValueError, "reference|node"):
            verify_dataset(out)

    def test_source_replay_catches_wrong_speaker(self):
        out = Path(self.build()["output_dir"])
        nodes = read_jsonl(out / "nodes.jsonl")
        node = next(row for row in nodes if row.get("speaker") == "派蒙" and row["status"] == "resolved")
        node["speaker"] = "旅行者"
        write_jsonl(out / "nodes.jsonl", nodes)
        self.rehash(out, "nodes.jsonl")
        with self.assertRaisesRegex(ValueError, "speaker|replay"):
            verify_dataset(out)

    def test_source_path_escape_is_rejected(self):
        out = Path(self.build()["output_dir"])
        nodes = read_jsonl(out / "nodes.jsonl")
        nodes[0]["source"]["raw_file"] = "../outside.json"
        write_jsonl(out / "nodes.jsonl", nodes)
        self.rehash(out, "nodes.jsonl")
        with self.assertRaisesRegex(ValueError, "outside|relative|source"):
            verify_dataset(out)

    def test_node_cannot_be_attached_to_other_scene_range(self):
        out = Path(self.build()["output_dir"])
        nodes = read_jsonl(out / "nodes.jsonl")
        scenes = read_jsonl(out / "scenes.jsonl")
        scenes[0]["source"]["span"][1] = nodes[0]["source"]["span"][1]
        write_jsonl(out / "scenes.jsonl", scenes)
        self.rehash(out, "scenes.jsonl")
        with self.assertRaisesRegex(ValueError, "containing|outside"):
            verify_dataset(out)

    def test_branch_reply_cannot_move_between_options(self):
        out = Path(self.build()["output_dir"])
        scenes = read_jsonl(out / "scenes.jsonl")
        choice = next(entry for entry in scenes[0]["flow"] if isinstance(entry, dict))
        first, second = choice["options"]
        first["flow"], second["flow"] = second["flow"], first["flow"]
        write_jsonl(out / "scenes.jsonl", scenes)
        self.rehash(out, "scenes.jsonl")
        with self.assertRaisesRegex(ValueError, "branch|containing|outside"):
            verify_dataset(out)

    def test_reply_source_range_prevents_swap_even_if_branch_tags_are_changed(self):
        out = Path(self.build()["output_dir"])
        scenes = read_jsonl(out / "scenes.jsonl")
        nodes = read_jsonl(out / "nodes.jsonl")
        node_map = {node["node_id"]: node for node in nodes}
        choice = next(entry for entry in scenes[0]["flow"] if isinstance(entry, dict))
        first, second = choice["options"]
        self.assertIn("response_source", first)
        first["flow"], second["flow"] = second["flow"], first["flow"]
        for option in (first, second):
            for identity in option["flow"]:
                node_map[identity]["branch_path"] = [{"choice_id": choice["choice_id"], "option_id": option["option_id"]}]
        write_jsonl(out / "scenes.jsonl", scenes)
        write_jsonl(out / "nodes.jsonl", nodes)
        self.rehash(out, "scenes.jsonl", "nodes.jsonl")
        with self.assertRaisesRegex(ValueError, "containing|outside"):
            verify_dataset(out)

    def test_choice_source_must_be_on_scene_page(self):
        out = Path(self.build()["output_dir"])
        scenes = read_jsonl(out / "scenes.jsonl")
        choice = next(entry for entry in scenes[0]["flow"] if isinstance(entry, dict))
        choice["source"]["page_id"] = 999
        write_jsonl(out / "scenes.jsonl", scenes)
        self.rehash(out, "scenes.jsonl")
        with self.assertRaisesRegex(ValueError, "page"):
            verify_dataset(out)

    def test_category_missing_page_remains_in_denominator(self):
        (self.raw / "category_members").mkdir()
        write_json(self.raw / "category_members/活动事件__test.json", ["不存在的原页"])
        out = Path(self.build()["output_dir"])
        pages = read_jsonl(out / "pages.jsonl")
        missing = [p for p in pages if p["status"] == "missing_page"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["page_title"], "不存在的原页")

    def test_series_metadata_is_not_counted_as_training_or_parse_failure(self):
        self.add_page("系列页", 14, "{{系列任务|系列任务名=系列页|任务类型=传说任务}}")
        (self.raw / "category_members").mkdir()
        write_json(self.raw / "category_members/传说任务__test.json", ["系列页"])
        out = Path(self.build()["output_dir"])
        pages = read_jsonl(out / "pages.jsonl")
        metadata = next(p for p in pages if p["page_id"] == 14)
        self.assertEqual(metadata["status"], "index_or_metadata")
        self.assertFalse(any(i.get("page_id") == 14 for i in read_jsonl(out / "issues.jsonl")))

    def test_index_and_parsed_share_one_source_page(self):
        write_json(self.raw / "archon_quests.json", {"index": [{"title": "合成任务"}]})
        out = Path(self.build()["output_dir"])
        pages = read_jsonl(out / "pages.jsonl")
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["page_id"], 12)

    def test_explicit_traveler_condition_does_not_create_utterance(self):
        self.add_page("合成任务", 12,
                      "==任务剧情==\n<tabber>空=\n*派蒙：哥哥。\n|-|荧=\n*派蒙：姐姐。\n</tabber>", parsed=True)
        out = Path(self.build()["output_dir"])
        self.assertEqual(verify_dataset(out)["choice_options"], 2)
        choice = read_jsonl(out / "scenes.jsonl")[0]["flow"][0]
        self.assertTrue(all(option["node_id"] is None for option in choice["options"]))
        choice["options"][0]["condition"] = None
        rows = read_jsonl(out / "scenes.jsonl")
        rows[0]["flow"][0] = choice
        write_jsonl(out / "scenes.jsonl", rows)
        self.rehash(out, "scenes.jsonl")
        with self.assertRaisesRegex(ValueError, "condition"):
            verify_dataset(out)

    def test_detached_fold_in_branch_keeps_unresolved_inherited_path(self):
        self.add_page("合成任务", 12,
                      "==任务剧情==\n{{剧情选项|选项1=甲|剧情1=派蒙：先说。\n"
                      "{{折叠|标题=额外对话|内容=*派蒙：分支里的额外发言。}}\n派蒙：后说。}}", parsed=True)
        out = Path(self.build()["output_dir"])
        scenes = read_jsonl(out / "scenes.jsonl")
        detached = next(scene for scene in scenes if scene.get("inherited_branch_path"))
        self.assertEqual(detached["status"], "unresolved")
        detached["status"] = "resolved"
        write_jsonl(out / "scenes.jsonl", scenes)
        self.rehash(out, "scenes.jsonl")
        with self.assertRaisesRegex(ValueError, "detached"):
            verify_dataset(out)


if __name__ == "__main__":
    unittest.main()
