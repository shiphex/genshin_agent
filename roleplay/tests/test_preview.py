"""Behavior checks for causal projection and loss-span selection, using synthetic text."""

import copy
import unittest

from roleplay.preview import SYSTEM_PROMPT, make_examples, validate_example
from roleplay.schema import allocate_output, safe_relative
from pathlib import Path
import tempfile
import json
from unittest.mock import patch


def node(node_id, text, speaker=None, *, kind="speech", status="resolved"):
    return {"node_id": node_id, "kind": kind, "speaker": speaker, "text": text,
            "source_kind": "wiki_excerpt", "status": status, "quality_flags": []}


def scene(flow, *, scene_id="s1", status="resolved"):
    return {"scene_id": scene_id, "page_id": 1, "family": "archon-quests", "flow": flow,
            "status": status, "quality_flags": []}


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.nodes = [node("e", "街边传来香味。", kind="environment"),
                      node("t", "下一步做什么？", "旅行者"),
                      node("p", "我闻到香味啦！", "派蒙"),
                      node("oa", "吃饭。", "旅行者", kind="choice_option"),
                      node("ob", "继续赶路。", "旅行者", kind="choice_option"),
                      node("pa", "好呀！", "派蒙"), node("pb", "好吧……", "派蒙"),
                      node("n", "东西都准备好了。", "店主"), node("last", "那就出发吧！", "派蒙"),
                      node("future", "后续秘密：钥匙在山洞。", "店主")]
        self.flow = ["e", "t", "p", {"choice_id": "c", "options": [
            {"option_id": "a", "node_id": "oa", "flow": ["pa"], "condition": None},
            {"option_id": "b", "node_id": "ob", "flow": ["pb"], "condition": None}]}, "n", "last", "future"]

    def supervised(self, example):
        return [example["text"][s["start"]:s["end"]] for s in example["supervised_spans"]]

    def test_mutually_exclusive_paths_and_only_paimon_supervised(self):
        for seed in range(8):
            rows, summary = make_examples(self.nodes, [scene(self.flow)], seed=seed)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(len(row["selected_options"]), 1)
            if row["selected_options"][0]["option_id"] == "a":
                self.assertIn("吃饭。", row["text"])
                self.assertNotIn("继续赶路。", row["text"])
                self.assertNotIn("好吧……", row["text"])
            else:
                self.assertNotIn("吃饭。", row["text"])
                self.assertIn("继续赶路。", row["text"])
                self.assertNotIn("好呀！", row["text"])
            self.assertNotIn("后续秘密", row["text"])
            self.assertEqual(summary["supervised_node_count"], 3)
            self.assertEqual(summary["unvisited_option_count"], 1)
            self.assertNotIn(SYSTEM_PROMPT, self.supervised(row))

    def test_target_prefix_contains_no_future_dialogue(self):
        rows, _ = make_examples(self.nodes, [scene(self.flow)])
        row = rows[0]
        first = row["supervised_spans"][0]
        prefix = row["text"][:first["start"]]
        for future in ("吃饭。", "继续赶路。", "东西都准备好了。", "那就出发吧！"):
            self.assertNotIn(future, prefix)
        self.assertIn("下一步做什么？", prefix)

    def test_single_turn_masks_historical_paimon_and_has_no_later_text(self):
        rows, _ = make_examples(self.nodes, [scene(self.flow)], mode="single-turn")
        self.assertEqual(len(rows), 3)
        self.assertEqual(self.supervised(rows[0]), ["我闻到香味啦！"])
        self.assertNotIn("东西都准备好了。", rows[0]["text"])
        self.assertIn("我闻到香味啦！", rows[1]["text"])
        self.assertNotIn("我闻到香味啦！", self.supervised(rows[1]))
        self.assertEqual(self.supervised(rows[-1]), ["那就出发吧！"])

    def test_zero_context_turns_means_target_only(self):
        rows, _ = make_examples(self.nodes, [scene(self.flow)], mode="single-turn", context_turns=0)
        self.assertNotIn("下一步做什么？", rows[0]["text"])
        self.assertNotIn("街边传来", rows[0]["text"])

    def test_unknown_context_is_a_barrier_not_a_silent_deletion(self):
        extra = node("unknown", "未解决的条件分支", kind="annotation", status="unresolved")
        rows, summary = make_examples(self.nodes + [extra], [scene(["p", "unknown", "n", "last"])])
        self.assertEqual(self.supervised(rows[0]), ["我闻到香味啦！"])
        self.assertNotIn("那就出发吧！", rows[0]["text"])
        self.assertEqual(summary["omission_counts"]["context_barrier"], 1)

    def test_private_thought_blocks_downstream_until_next_scene(self):
        thought = node("private", "不能让派蒙知道的打算", "旅行者", status="excluded")
        rows, summary = make_examples(self.nodes + [thought],
                                      [scene(["private", "p"]), scene(["last"], scene_id="s2")])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scene_id"], "s2")
        self.assertNotIn("不能让派蒙知道", rows[0]["text"])
        self.assertEqual(summary["omission_counts"]["context_barrier"], 1)

    def test_scene_boundaries_never_share_history(self):
        rows, _ = make_examples(self.nodes, [scene(["t", "p"]), scene(["n", "last"], scene_id="s2")])
        self.assertNotIn("下一步做什么？", rows[1]["text"])
        self.assertNotIn("我闻到香味啦！", rows[1]["text"])

    def test_budget_split_does_not_repeat_supervision_or_cut_target(self):
        nodes = []
        for i in range(6):
            nodes.extend([node(f"t{i}", "旅行者说" + str(i) * 22, "旅行者"),
                          node(f"p{i}", "派蒙说" + str(i) * 18, "派蒙")])
        rows, summary = make_examples(nodes, [scene([n["node_id"] for n in nodes])], max_chars=130)
        self.assertGreater(len(rows), 1)
        self.assertEqual(summary["supervised_node_count"], 6)
        self.assertTrue(all(len(row["text"]) <= 130 for row in rows))
        supervised = [span["node_id"] for row in rows for span in row["supervised_spans"]]
        self.assertEqual(len(supervised), len(set(supervised)))
        self.assertTrue(summary["input_node_occurrences"] >= summary["unique_input_nodes"])

    def test_overlong_target_is_reported_not_truncated(self):
        rows, summary = make_examples([node("p", "一" * 500, "派蒙")], [scene(["p"])], max_chars=90)
        self.assertEqual(rows, [])
        self.assertEqual(summary["omission_counts"], {"target_exceeds_character_budget": 1})

    def test_consecutive_same_speaker_is_reversible_and_masks_bodies_only(self):
        nodes = [node("p1", "第一句。", "派蒙"), node("p2", "第二句。", "派蒙")]
        rows, summary = make_examples(nodes, [scene(["p1", "p2"])])
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.supervised(rows[0]), ["第一句。", "第二句。"])
        segments = [s for s in rows[0]["segments"] if s["kind"] == "speech"]
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]["node_ids"], ["p1", "p2"])
        self.assertEqual(summary["supervised_node_count"], 2)

    def test_narration_breaks_consecutive_merge(self):
        nodes = [node("p1", "第一句。", "派蒙"), node("e1", "风停了。", kind="environment"),
                 node("p2", "第二句。", "派蒙")]
        rows, _ = make_examples(nodes, [scene(["p1", "e1", "p2"])], mode="single-turn")
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.supervised(rows[1]), ["第二句。"])

    def test_nested_choice_and_reproducible_seed(self):
        flow = [{"choice_id": "outer", "options": [{"option_id": "only", "node_id": "oa", "flow": self.flow[3:4]}]}, "last"]
        first = make_examples(self.nodes, [scene(flow)], seed=15)
        second = make_examples(self.nodes, [scene(flow)], seed=15)
        self.assertEqual(first, second)
        self.assertEqual(len(first[0][0]["selected_options"]), 2)

    def test_traveler_condition_is_consistent_across_choices_and_scenes(self):
        nodes = [node("a1", "空版本一", "派蒙"), node("l1", "荧版本一", "派蒙"),
                 node("a2", "空版本二", "派蒙"), node("l2", "荧版本二", "派蒙")]
        def variant(index):
            return {"choice_id": f"c{index}", "options": [
                {"option_id": f"a{index}", "node_id": None, "condition": {"traveler": "空"}, "flow": [f"a{index}"]},
                {"option_id": f"l{index}", "node_id": None, "condition": {"traveler": "荧"}, "flow": [f"l{index}"]}]}
        for traveler in ("空", "荧"):
            for seed in range(4):
                rows, _ = make_examples(nodes, [scene([variant(1)]), scene([variant(2)], scene_id="s2")],
                                        seed=seed, traveler=traveler)
                text = "".join(row["text"] for row in rows)
                self.assertIn(traveler + "版本一", text)
                self.assertIn(traveler + "版本二", text)
                other = "荧" if traveler == "空" else "空"
                self.assertNotIn(other + "版本", text)

    def test_choices_after_last_target_are_not_counted_as_visited(self):
        rows, summary = make_examples(self.nodes, [scene(["p", {"choice_id": "c", "options": [
            {"option_id": "a", "node_id": "oa", "condition": None, "flow": ["n"]}]}])])
        self.assertEqual(rows[0]["selected_options"], [])
        self.assertEqual(summary["selected_option_count"], 0)
        self.assertEqual(summary["unvisited_option_count"], 1)

    def test_empty_condition_branch_still_breaks_utterance_merging(self):
        nodes = [node("p1", "前一句。", "派蒙"), node("p2", "后一句。", "派蒙")]
        flow = ["p1", {"choice_id": "empty-condition", "options": [
            {"option_id": "a", "node_id": None, "condition": {"traveler": "空"}, "flow": []},
            {"option_id": "l", "node_id": None, "condition": {"traveler": "荧"}, "flow": []}]}, "p2"]
        rows, _ = make_examples(nodes, [scene(flow)], mode="single-turn")
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.supervised(rows[0]), ["前一句。"])
        self.assertEqual(self.supervised(rows[1]), ["后一句。"])

    def test_corrupt_mask_and_non_target_mask_are_rejected(self):
        rows, _ = make_examples(self.nodes, [scene(["t", "p"])])
        node_map = {n["node_id"]: n for n in self.nodes}
        wrong = copy.deepcopy(rows[0])
        wrong["supervised_spans"][0]["start"] -= 1
        with self.assertRaisesRegex(ValueError, "span"):
            validate_example(wrong, node_map)
        wrong = copy.deepcopy(rows[0])
        wrong["supervised_spans"][0]["node_id"] = "t"
        with self.assertRaisesRegex(ValueError, "non-target"):
            validate_example(wrong, node_map)

    def test_invalid_budgets_and_unknown_mode(self):
        for kwargs in ({"max_chars": 0}, {"max_chars": -1}, {"context_turns": -1}, {"mode": "tokens"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                make_examples(self.nodes, [scene(self.flow)], **kwargs)

    def test_unresolved_scene_cannot_masquerade_as_linear(self):
        rows, summary = make_examples(self.nodes, [scene(["p"], status="unresolved")])
        self.assertEqual(rows, [])
        self.assertEqual(summary["omission_counts"], {"unresolved_scene": 1})

    def test_private_scene_flag_is_not_ignored(self):
        private = scene(["p"])
        private["quality_flags"] = ["private_or_offstage"]
        rows, _ = make_examples(self.nodes, [private])
        self.assertEqual(rows, [])


class PreviewArtifactTests(unittest.TestCase):
    def setUp(self):
        from roleplay.dataset import build_dataset
        from roleplay.schema import write_json
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.raw = self.base / "raw"
        (self.raw / "pages").mkdir(parents=True)
        (self.raw / "parsed/archon-quests").mkdir(parents=True)
        text = "==任务剧情==\n*旅行者：去哪里？\n*派蒙：去街边看看！"
        write_json(self.raw / "pages/synthetic.json", {"query": {"pages": {"1": {
            "pageid": 1, "title": "合成任务", "ns": 0,
            "revisions": [{"slots": {"main": {"*": text}}}]}}}})
        write_json(self.raw / "parsed/archon-quests/synthetic.json", {"source_title": "合成任务", "page_id": 1})
        self.dataset = Path(build_dataset(self.raw, self.base / "dataset")["output_dir"])

    def test_end_to_end_preview_and_execution_source_snapshot(self):
        from roleplay.preview import preview_dataset
        from roleplay.schema import read_jsonl, sha256_file
        result = preview_dataset(self.dataset, output_dir=self.base / "preview")
        output = Path(result["output_dir"])
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["parameters"]["traveler"], "空")
        self.assertEqual(manifest["dataset_manifest_sha256"], sha256_file(self.dataset / "manifest.json"))
        for name, expected in manifest["artifacts"].items():
            self.assertEqual(sha256_file(output / name), expected)
        self.assertIn("roleplay/preview.py", manifest["source_files"])
        example = read_jsonl(output / "examples.jsonl")[0]
        self.assertIn("去街边看看！", example["text"])
        self.assertEqual(len(example["supervised_spans"]), 1)

    def test_failure_retains_failed_manifest(self):
        from roleplay.preview import preview_dataset
        target = self.base / "failed-preview"
        with patch("roleplay.preview._write_preview", side_effect=OSError("synthetic write failure")):
            with self.assertRaises(OSError):
                preview_dataset(self.dataset, output_dir=target)
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "failed")

    def test_rejects_corrupt_dataset_before_allocating_preview(self):
        from roleplay.preview import preview_dataset
        target = self.base / "should-not-exist"
        with (self.dataset / "nodes.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
        with self.assertRaises(ValueError):
            preview_dataset(self.dataset, output_dir=target)
        self.assertFalse(target.exists())


class OutputSafetyTests(unittest.TestCase):
    def test_protected_input_and_existing_output_are_not_modified(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            raw = base / "raw"
            raw.mkdir()
            for target in (raw, raw / "nested", base):
                with self.subTest(target=target), self.assertRaises(ValueError):
                    allocate_output(base / "outputs", target, protected=(raw,))
            output = allocate_output(base / "outputs", protected=(raw,))
            with self.assertRaises(FileExistsError):
                allocate_output(base / "outputs", output, protected=(raw,))

    def test_relative_escape_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                safe_relative(Path(directory), "../outside")


if __name__ == "__main__":
    unittest.main()
