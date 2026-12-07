"""Synthetic structure tests; no frozen data is required by this suite."""

import hashlib
import unittest

from roleplay.markup import MarkupError, display, parse_template
from roleplay.parser import parse_page, render_fragment


def parse(text):
    page = {"page_id": 7, "page_title": "合成任务", "raw_file": "pages/synthetic.json",
            "json_pointer": "/query/pages/7/revisions/0/slots/main/*", "family": "archon-quests",
            "wikitext_sha256": hashlib.sha256(text.encode()).hexdigest(), "revision_id": None}
    return parse_page(text, page)


class MarkupTests(unittest.TestCase):
    def test_balanced_nested_parameters(self):
        text = "{{剧情选项|选项1=[[页面|显示]]|剧情1=派蒙：{{颜色|红|你好}}|选项2=再见}}"
        template = parse_template(text)
        self.assertEqual([p.key for p in template.params], ["选项1", "剧情1", "选项2"])
        self.assertEqual(text[template.params[0].start:template.params[0].end], "[[页面|显示]]")

    def test_known_display_and_tooltip(self):
        self.assertEqual(display("{{颜色|红|[[页面|显示]]}}{{#info:编者说明}}与{{注音|名字|读音}}"), "显示与名字")

    def test_unknown_is_not_flattened(self):
        with self.assertRaises(MarkupError): display("{{未知|这里不一定是台词}}")
        with self.assertRaises(MarkupError): parse_template("{{剧情选项|选项1=没有结束")

    def test_only_parameterless_player_placeholders_are_supported(self):
        self.assertEqual(display("你好，{{玩家名}}与{{玩家昵称}}。"), "你好，{玩家名}与{玩家名}。")
        for fragment in ("{{PAGENAME}}", "{{PAGENAME|忽略的参数}}", "{{玩家名|别名}}", "{{玩家昵称|name=某人}}"):
            with self.subTest(fragment=fragment), self.assertRaises(MarkupError):
                display(fragment)


class ParserTests(unittest.TestCase):
    def assert_replay(self, text, result):
        for node in result["nodes"]:
            if node["status"] != "resolved": continue
            a, b = node["source"]["span"]
            rendered = render_fragment(text[a:b], node["source"]["display_rule"])
            self.assertEqual(rendered["text"], node["text"])
            self.assertEqual(rendered["speaker"], node["speaker"])

    def test_linear_scene_and_source_occurrences(self):
        text = "{{任务|任务描述=不能提取简介}}\n==任务剧情==\n===第一处===\n*派蒙：你好。\n*旅行者：你好。\n*派蒙：你好。\n===第二处===\n*派蒙：再见。\n==奖励==\n*派蒙：不应提取。"
        result = parse(text)
        self.assertEqual([n["text"] for n in result["nodes"]], ["你好。", "你好。", "你好。", "再见。"])
        self.assertEqual(len(result["scenes"]), 2)
        self.assertNotEqual(result["nodes"][0]["source"]["span"], result["nodes"][2]["source"]["span"])
        self.assert_replay(text, result)
        self.assertEqual(parse(text), result)

    def test_exclusive_options_and_common_suffix(self):
        text = "==任务剧情==\n*派蒙：前文。\n{{剧情选项|选项1=甲|剧情1=派蒙：甲回应。|选项2=乙|剧情2=派蒙：乙回应。}}\n*派蒙：共同后文。"
        result = parse(text)
        scene = result["scenes"][0]
        choice = scene["flow"][1]
        self.assertEqual(len(choice["options"]), 2)
        index = {n["node_id"]: n for n in result["nodes"]}
        self.assertEqual(index[choice["options"][0]["flow"][0]]["text"], "甲回应。")
        self.assertEqual(index[choice["options"][1]["flow"][0]]["text"], "乙回应。")
        self.assertEqual(index[scene["flow"][2]]["text"], "共同后文。")
        self.assert_replay(text, result)

    def test_nested_choice(self):
        text = "==任务剧情==\n{{剧情选项|选项1=外甲|剧情1=派蒙：甲。{{剧情选项|选项1=内甲|剧情1=派蒙：内甲。|选项2=内乙|剧情2=派蒙：内乙。}}|选项2=外乙|剧情2=派蒙：乙。}}"
        result = parse(text)
        choice = result["scenes"][0]["flow"][0]
        branch = choice["options"][0]["flow"]
        self.assertEqual(len(branch), 2)
        self.assertIn("choice_id", branch[1])
        self.assert_replay(text, result)

    def test_plot_template_and_person_template(self):
        text = "{{任务|任务描述=简介}}\n{{剧情|章节名称1=任务剧情|段落名称1.1=酒馆|内容1.1={{人物对话|左|派蒙|你好，{{注音|名字|注音}}！}}|段落名称1.2=空场景|内容1.2=}}"
        result = parse(text)
        self.assertEqual(len(result["scenes"]), 1)
        self.assertEqual(result["scenes"][0]["title"], "酒馆")
        self.assertEqual(result["nodes"][0]["speaker"], "派蒙")
        self.assertEqual(result["nodes"][0]["text"], "你好，名字！")
        self.assert_replay(text, result)

    def test_optional_fold_is_own_scene(self):
        text = "==任务剧情==\n*派蒙：主线前。\n{{折叠|标题=额外对话|内容=*派蒙：可选。|折叠=是}}\n*派蒙：主线后。"
        result = parse(text)
        self.assertEqual(len(result["scenes"]), 3)
        extra = next(s for s in result["scenes"] if s["title"] == "额外对话")
        index = {n["node_id"]: n for n in result["nodes"]}
        self.assertEqual([index[x]["text"] for x in extra["flow"]], ["可选。"])
        main = [s for s in result["scenes"] if s is not extra]
        self.assertEqual([[index[x]["text"] for x in s["flow"]] for s in main], [["主线前。"], ["主线后。"]])
        self.assert_replay(text, result)

    def test_unknown_and_private_are_barriers(self):
        text = "==任务剧情==\n*派蒙：前。\n{{未知|不要拼接}}\n*旅行者：（心里想。）\n*派蒙：后。"
        result = parse(text)
        self.assertEqual([n["status"] for n in result["nodes"]], ["resolved", "unresolved", "excluded", "resolved"])
        self.assertEqual(result["nodes"][1]["text"], "")
        self.assert_replay(text, result)

    def test_public_speech_mentions_viewpoint_is_not_private(self):
        text = "==任务剧情==\n*派蒙：从我的视角来看，大家的内心都很强大！"
        result = parse(text)
        self.assertEqual(result["nodes"][0]["status"], "resolved")

    def test_unknown_speaker_label_preserved_without_identity_guess(self):
        text = "==任务剧情==\n*？？？：你好。\n*派蒙：你是谁？"
        result = parse(text)
        self.assertEqual(result["nodes"][0]["status"], "resolved")
        self.assertEqual(result["nodes"][0]["speaker"], "？？？")
        self.assertIn("unidentified_speaker", result["nodes"][0]["quality_flags"])
        self.assert_replay(text, result)

    def test_private_or_condition_titles_exclude_whole_scene(self):
        for text in ("==任务剧情==\n===内心独白===\n*派蒙：不能作为公开台词。",
                     "{{剧情|段落名称1.1=另一边|内容1.1=*派蒙：不能作为公开台词。}}",
                     "==任务剧情==\n{{折叠|标题=场外对话|内容=*派蒙：不能作为公开台词。}}"):
            with self.subTest(text=text):
                result = parse(text)
                scenes = [s for s in result["scenes"] if s["flow"]]
                self.assertTrue(scenes)
                self.assertTrue(all(s["status"] == "excluded" for s in scenes))
        result = parse("==任务剧情==\n===当任务完成时===\n*派蒙：条件未绑定。")
        self.assertEqual(result["scenes"][0]["status"], "unresolved")

    def test_horizontal_separator_keeps_following_independent_scene(self):
        text = "==任务剧情==\n*派蒙：前段。\n----\n*派蒙：后段。"
        result = parse(text)
        index = {n["node_id"]: n for n in result["nodes"]}
        self.assertEqual([[index[x]["text"] for x in s["flow"]] for s in result["scenes"]], [["前段。"], ["后段。"]])
        self.assert_replay(text, result)

    def test_optional_fold_inside_branch_is_not_unconditional_training_scene(self):
        text = "==任务剧情==\n{{剧情选项|选项1=甲|剧情1={{折叠|标题=额外对话|内容=*派蒙：仅甲分支。}}|选项2=乙|剧情2=派蒙：乙。}}"
        result = parse(text)
        extra = next(s for s in result["scenes"] if s["title"] == "额外对话")
        self.assertEqual(extra["status"], "unresolved")
        self.assertTrue(extra["inherited_branch_path"])
        node = next(n for n in result["nodes"] if n["text"] == "仅甲分支。")
        self.assertEqual(node["branch_path"], extra["inherited_branch_path"])

    def test_private_parent_restriction_reaches_optional_fold(self):
        text = "==任务剧情==\n===场外对话===\n{{折叠|标题=额外对话|内容=*派蒙：不能独立作为公开发言。}}"
        result = parse(text)
        self.assertTrue(all(s["status"] == "excluded" for s in result["scenes"]))

    def test_private_heading_ancestor_restricts_nested_public_title(self):
        text = "==任务剧情==\n===另一边===\n====与神秘人对话====\n*旅行者：这是秘密。\n*派蒙：我知道了。"
        result = parse(text)
        scene = next(s for s in result["scenes"] if s["flow"])
        self.assertEqual(scene["title"], "与神秘人对话")
        self.assertEqual(scene["status"], "excluded")
        self.assertIn("inherited_heading_restriction", scene["quality_flags"])

    def test_plot_container_under_private_heading_inherits_scope(self):
        text = "==任务剧情==\n===另一边===\n{{剧情|章节名称1=任务剧情|段落名称1.1=与神秘人对话|内容1.1=*派蒙：保密。}}"
        result = parse(text)
        scene = next(s for s in result["scenes"] if s["title"] == "与神秘人对话")
        self.assertEqual(scene["status"], "excluded")

    def test_sibling_heading_leaves_private_ancestor_scope(self):
        text = "==任务剧情==\n===另一边===\n====与神秘人对话====\n*派蒙：秘密。\n===返回广场===\n*旅行者：回来了。\n*派蒙：大家好。"
        result = parse(text)
        scenes = {s["title"]: s for s in result["scenes"] if s["flow"]}
        self.assertEqual(scenes["与神秘人对话"]["status"], "excluded")
        self.assertEqual(scenes["返回广场"]["status"], "resolved")

    def test_condition_heading_ancestor_restricts_nested_public_title(self):
        text = "==任务剧情==\n===完成另一项任务后===\n====与居民对话====\n*派蒙：这段有前置条件。\n===返回广场===\n*派蒙：公开。"
        result = parse(text)
        scenes = {s["title"]: s for s in result["scenes"] if s["flow"]}
        self.assertEqual(scenes["与居民对话"]["status"], "unresolved")
        self.assertEqual(scenes["返回广场"]["status"], "resolved")

    def test_plot_chapter_restriction_reaches_ordinary_paragraph(self):
        for chapter, status in (("另一边", "excluded"), ("完成任务后", "unresolved")):
            text = "{{剧情|章节名称1=" + chapter + "|段落名称1.1=与居民对话|内容1.1=*派蒙：需限制。}}"
            with self.subTest(chapter=chapter):
                result = parse(text)
                self.assertEqual(result["scenes"][0]["status"], status)
                self.assertIn("inherited_chapter_restriction", result["scenes"][0]["quality_flags"])

    def test_separator_inside_branch_not_promoted_to_unconditional_scene(self):
        text = "==任务剧情==\n{{剧情选项|选项1=甲|剧情1=派蒙：前。\n----\n派蒙：后。|选项2=乙|剧情2=派蒙：乙。}}"
        result = parse(text)
        self.assertEqual(len(result["scenes"]), 1)
        self.assertEqual(len(result["scenes"][0]["flow"][0]["options"][0]["flow"]), 3)

    def test_unsupported_fold_has_one_barrier_reference(self):
        text = "==任务剧情==\n*派蒙：前。\n{{折叠框|开始|标题=资料}}\n*派蒙：后。\n{{折叠框|结束}}"
        result = parse(text)
        references = result["scenes"][0]["flow"]
        self.assertEqual(len(references), len(set(references)))

    def test_unresolved_option_keeps_choice_option_kind(self):
        text = "==任务剧情==\n{{剧情选项|选项1=拆除[[文件:icon.png|20px]]+25}}"
        result = parse(text)
        node = result["nodes"][0]
        self.assertEqual(node["kind"], "choice_option")
        self.assertEqual(node["status"], "unresolved")

    def test_template_media_tabber_does_not_put_none_in_flow(self):
        text = "==任务剧情==\n{{#tag:tabber|空=[[file:one.png]]{{!}}-{{!}}荧=[[file:two.png]]}}\n*派蒙：公开发言。"
        result = parse(text)
        self.assertEqual(len(result["scenes"][0]["flow"]), 1)
        self.assertTrue(all(x is not None for x in result["scenes"][0]["flow"]))

    def test_template_tabber_condition_is_not_traveler_utterance(self):
        text = "==任务剧情==\n{{#tag:tabber|空=*派蒙：哥哥。{{!}}-{{!}}荧=*派蒙：姐姐。}}"
        result = parse(text)
        choice = result["scenes"][0]["flow"][0]
        self.assertEqual({o["condition"]["traveler"] for o in choice["options"]}, {"空", "荧"})
        self.assert_replay(text, result)

    def test_tabber_explicit_traveler_conditions(self):
        text = "==任务剧情==\n<tabber>空=\n*派蒙：哥哥。\n|-|荧=\n*派蒙：姐姐。\n</tabber>\n*派蒙：共同。"
        result = parse(text)
        choice = result["scenes"][0]["flow"][0]
        self.assertEqual({o["condition"]["traveler"] for o in choice["options"]}, {"空", "荧"})
        self.assertTrue(all(o["node_id"] is None for o in choice["options"]))
        self.assert_replay(text, result)

    def test_unknown_tabber_condition_blocks(self):
        text = "==任务剧情==\n<tabber>某条件=\n*派蒙：甲。\n|-|另一条件=\n*派蒙：乙。\n</tabber>\n*派蒙：后。"
        result = parse(text)
        self.assertEqual(result["nodes"][0]["status"], "unresolved")
        self.assertTrue(any(i["reason"] == "unresolved_tabber_condition" for i in result["issues"]))

    def test_branch_response_br_keeps_positions(self):
        text = "==任务剧情==\n{{剧情选项|选项1=甲|剧情1=派蒙：一。<br>派蒙：二。}}"
        result = parse(text)
        self.assertEqual([n["text"] for n in result["nodes"]], ["甲", "一。", "二。"])
        self.assert_replay(text, result)


if __name__ == "__main__":
    unittest.main()
