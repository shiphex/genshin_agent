"""Extract a conservative, branch-preserving roleplay view of frozen WikiText."""

from bisect import bisect_left
import re

from .markup import MarkupError, display, parse_template, protected_spans, values
from .schema import make_source, stable_id


HEADING = re.compile(r"(?m)^(={2,6})\s*(.*?)\s*\1[ \t]*$")
PLOT_HEADING = re.compile(r"^(?:任务剧情|剧情对话|任务对话|活动剧情|剧情|后续剧情|挑战中剧情|彩蛋对话)(?:[·：:].*)?$")
NON_PLOT_HEADING = re.compile(r"攻略|奖励|教程|任务前置|任务相关|任务接取|注释|参考|来源|活动玩法|任务流程|相关道具|成就|任务条件")
PRIVATE = re.compile(r"内心|心想|心声|心中(?:想|默)|画外|场外|另一边|与此同时|镜头|视角|回忆画面|独白")
CONDITION = re.compile(r"^(?:当|若|如果|选择|完成|未完成|战斗|击败|挑战|第一次|再次|每日|任务后|任务前)")
SPEECH = re.compile(r"^[ \t]*[*:;#]*[ \t]*([^\n:：]{1,100})[:：]([\s\S]*)$")
BR = re.compile(r"<br\s*/?>", re.I)


def _title_status(title):
    try:
        title = display(title)
    except MarkupError:
        return "unresolved"
    return _visible_title_status(title)


def _visible_title_status(title):
    return "excluded" if PRIVATE.search(title) else "unresolved" if CONDITION.match(title) else "resolved"


def _stricter_status(*statuses):
    if "excluded" in statuses:
        return "excluded"
    return "unresolved" if "unresolved" in statuses else "resolved"


def render_fragment(fragment, rule):
    """Replay a source unit without relying on the surrounding parser state."""
    if rule == "speech":
        m = SPEECH.match(fragment.strip())
        if not m:
            raise MarkupError("invalid_speech")
        speaker = display(m[1])
        if not speaker or re.search(r"[。\n]", speaker):
            raise MarkupError("invalid_speaker")
        text = display(m[2])
    elif rule == "person_template":
        template = parse_template(fragment)
        if template.end != len(fragment) or template.name != "人物对话":
            raise MarkupError("invalid_person_template")
        p = values(fragment, template)
        if not {"2", "3"} <= set(p) or set(p) - {"1", "2", "3"}:
            raise MarkupError("unknown_person_template_shape")
        speaker, text = display(p["2"]), display(p["3"])
    elif rule == "choice_option":
        speaker, text = "旅行者", display(fragment)
    elif rule in {"environment", "annotation"}:
        speaker, text = None, display(re.sub(r"^[ \t]*[:;*]+[ \t]*", "", fragment))
    elif rule == "task_description":
        template = parse_template(fragment)
        p = values(fragment, template)
        if template.name != "任务描述" or "1" not in p:
            raise MarkupError("invalid_task_description")
        speaker, text = None, display(p["1"])
    else:
        raise MarkupError("unknown_display_rule:" + str(rule))
    if not text:
        raise MarkupError("empty_display_text")
    return {"text": text, "speaker": speaker}


class _Parser:
    def __init__(self, text, page):
        self.text, self.page = text, page
        self.nodes, self.scenes, self.issues = [], [], []
        self.node_index = {}
        self.depth = 0
        # Discovery keeps raw positions but cannot enter comments/nowiki. Scan
        # chronologically: comment markers inside nowiki (and vice versa) are inert.
        self.protected = list(protected_spans(text))
        self.protected_starts = [start for start, _, _, _ in self.protected]
        self.protected_by_start = {start: (kind, end, closed) for start, kind, end, closed in self.protected}
        parts, pos = [], 0
        for start, kind, end, closed in self.protected:
            parts.extend((text[pos:start], re.sub(r"[^\r\n]", " ", text[start:end])))
            if not closed:
                self.issue("incomplete_" + kind, start, end)
            pos = end
        parts.append(text[pos:])
        self.structure = "".join(parts)

    def next_protected(self, start, end):
        index = bisect_left(self.protected_starts, start)
        if index < len(self.protected) and self.protected[index][0] < end:
            return self.protected[index]
        return None

    def source(self, start, end, rule="annotation"):
        return make_source(self.page, start, end, rule)

    def issue(self, reason, start, end, scene=None, detail=None):
        item = {"reason": reason, "source": self.source(start, end)}
        if scene:
            item["scene_id"] = scene["scene_id"]
        if detail:
            item["detail"] = detail
        self.issues.append(item)

    def scene(self, title, start, end, flags=(), *, title_status=None):
        scene_id = stable_id("scene", self.page["raw_file"], start, title)
        status = _title_status(title) if title_status is None else title_status
        scene = {"scene_id": scene_id, "page_id": self.page.get("page_id"),
                 "page_title": self.page.get("page_title"), "family": self.page.get("family"),
                 "title": title, "flow": [], "status": status, "quality_flags": list(flags),
                 "source": self.source(start, end)}
        if status == "excluded": scene["quality_flags"].append("private_or_offstage")
        elif status == "unresolved": scene["quality_flags"].append("condition_requires_review")
        self.scenes.append(scene)
        return scene

    def parameter_scene(self, title_param, default, fallback, start, end, flags=()):
        """Keep an unreadable source title restricted even with a display label."""
        try:
            title = display(self.text[title_param.start:title_param.end]) if title_param else default
        except MarkupError as error:
            scene = self.scene(fallback, start, end, (*flags, "unresolved_title"), title_status="unresolved")
            self.issue("unresolved_title", title_param.start, title_param.end, scene, str(error))
            return scene
        return self.scene(title, start, end, flags, title_status=_visible_title_status(title))

    def node(self, start, end, rule, scene, branch=(), forced_flags=(), forced_status=None):
        fragment = self.text[start:end]
        flags = list(forced_flags)
        try:
            rendered = ({"text": "", "speaker": None}
                        if rule == "annotation" and forced_status in {"unresolved", "excluded"}
                        else render_fragment(fragment, rule))
            status = forced_status or "resolved"
            kind = {"speech": "speech", "person_template": "speech", "choice_option": "choice_option",
                    "environment": "environment", "task_description": "environment", "annotation": "annotation"}[rule]
            if ((kind == "environment" and PRIVATE.search(rendered["text"]))
                or (kind == "speech" and PRIVATE.search(rendered["speaker"]))
                or (kind == "speech" and rendered["speaker"] in {"旅行者", "空", "荧"}
                    and re.match(r"^[（(].*[）)]$", rendered["text"], re.S))):
                flags.append("private_or_offstage")
                status = "excluded"
            if kind == "speech" and ("？" in rendered["speaker"] or "?" in rendered["speaker"]):
                flags.append("unidentified_speaker")
                # Explicit unknown labels are preserved; no identity is inferred.
            if kind == "environment" and CONDITION.match(rendered["text"]):
                flags.append("condition_requires_review")
                status = "unresolved"
        except (MarkupError, KeyError) as error:
            rendered = {"text": "", "speaker": None}
            kind = "choice_option" if rule == "choice_option" else "annotation"
            status = "unresolved"
            flags.append(str(error))
            self.issue("unresolved_display", start, end, scene, str(error))
        node_id = stable_id("node", self.page["raw_file"], start, end, rule)
        if node_id not in self.node_index:
            node = {"node_id": node_id, "scene_id": scene["scene_id"], "kind": kind,
                    **rendered, "source": self.source(start, end, rule),
                    "source_kind": "wiki_annotation" if kind == "annotation" else "wiki_excerpt",
                    "status": status, "quality_flags": sorted(set(flags)), "branch_path": list(branch)}
            self.nodes.append(node)
            self.node_index[node_id] = node
        return node_id

    def barrier(self, start, end, scene, branch, reason):
        self.issue(reason, start, end, scene)
        return self.node(start, end, "annotation", scene, branch, (reason,), "unresolved")

    def trim(self, start, end):
        while start < end and self.text[start].isspace(): start += 1
        while end > start and self.text[end - 1].isspace(): end -= 1
        return start, end

    def choice(self, template, scene, branch):
        params = {}
        for p in template.params:
            if p.key in params:
                return self.barrier(template.start, template.end, scene, branch, "duplicate_choice_parameter")
            params[p.key] = p
        keys = sorted((k for k in params if re.fullmatch(r"选项\d+", k)), key=lambda k: int(k[2:]))
        known = set(keys) | {"剧情" + k[2:] for k in keys}
        if not keys or set(params) - known:
            return self.barrier(template.start, template.end, scene, branch, "unsupported_choice_parameters")
        choice_id = stable_id("choice", self.page["raw_file"], template.start)
        options = []
        for key in keys:
            p = params[key]
            start, end = self.trim(p.start, p.end)
            option_id = stable_id("option", choice_id, key)
            path = (*branch, {"choice_id": choice_id, "option_id": option_id})
            node_id = self.node(start, end, "choice_option", scene, path)
            response = params.get("剧情" + key[2:])
            flow = self.content(response.start, response.end, scene, path) if response else []
            option = {"option_id": option_id, "node_id": node_id, "flow": flow, "condition": None}
            if response:
                option["response_source"] = self.source(response.start, response.end, "branch")
            options.append(option)
        return {"choice_id": choice_id, "options": options,
                "source": self.source(template.start, template.end)}

    def folded(self, template, scene, branch):
        params = {p.key: p for p in template.params}
        body = params.get("内容") or params.get("2")
        title_param = params.get("标题") or params.get("1")
        if body is None:
            self.issue("unsupported_fold", template.start, template.end, scene)
            return False
        extra = self.parameter_scene(title_param, "折叠对话", "标题未解析的折叠对话",
                                     body.start, body.end, ("independent_optional_dialogue",))
        if branch:
            extra["inherited_branch_path"] = list(branch)
            extra["quality_flags"].append("conditional_optional_dialogue")
            if extra["status"] == "resolved": extra["status"] = "unresolved"
        if scene["status"] != "resolved":
            extra["status"] = _stricter_status(extra["status"], scene["status"])
            extra["quality_flags"].append("inherited_scene_restriction")
        extra["flow"] = self.content(body.start, body.end, extra, branch)
        return True

    def tabber(self, start, end, scene, branch, is_template=False):
        """Only explicit Aether/Lumine variants are treated as known conditions."""
        fragment = self.text[start:end]
        if is_template:
            t = parse_template(self.text, start, end)
            pipe = self.structure.find("|", start + 2, t.end)
            if pipe < 0:
                return self.barrier(start, end, scene, branch, "unsupported_tabber")
            body_start = pipe + 1
            inner = self.structure[body_start:t.end - 2]
            bounds = [(m.start(), m.end()) for m in re.finditer(r"\{\{!\}\}-\{\{!\}\}", inner)]
        else:
            opening = re.match(r"<tabber\b[^>]*>", fragment, re.I)
            body_start = start + opening.end()
            inner = self.structure[body_start:end - len("</tabber>")]
            bounds = [(m.start(), m.end()) for m in re.finditer(r"\|-\|", inner)]
        pieces, pos = [], 0
        for a, b in bounds:
            pieces.append((pos, a)); pos = b
        pieces.append((pos, len(inner)))
        variants = []
        for a, b in pieces:
            match = re.match(r"\s*([^=\n]+)\s*=", inner[a:b])
            if not match:
                return self.barrier(start, end, scene, branch, "unsupported_tabber")
            label = match[1].strip()
            variants.append((label, body_start + a + match.end(), body_start + b))
        if not re.search(r"派蒙|旅行者|人物对话|剧情选项|^[*：:]", inner, re.M) and re.search(r"\[\[(?:file|image|文件|图像):", inner, re.I):
            self.issue("non_dialogue_media", start, end, scene)
            return None
        if len(variants) != 2 or {x[0] for x in variants} != {"空", "荧"}:
            return self.barrier(start, end, scene, branch, "unresolved_tabber_condition")
        choice_id = stable_id("condition", self.page["raw_file"], start)
        options = []
        for label, a, b in variants:
            option_id = stable_id("option", choice_id, label)
            path = (*branch, {"choice_id": choice_id, "option_id": option_id})
            options.append({"option_id": option_id, "node_id": None,
                            "condition": {"traveler": label}, "flow": self.content(a, b, scene, path),
                            "response_source": self.source(a, b, "branch")})
        return {"choice_id": choice_id, "options": options, "source": self.source(start, end)}

    def plain(self, start, end, scene, branch):
        flow = []
        # A <br> can delimit two speakers inside a response parameter. Its
        # absolute position is retained; repeated lines are never found anew.
        breaks, pos = [], start
        while pos < end:
            if self.structure.startswith("{{", pos):
                try: pos = parse_template(self.text, pos, end).end
                except MarkupError: break
            elif self.structure.startswith("[[", pos):
                close = self.structure.find("]]", pos + 2, end)
                if close < 0: break
                pos = close + 2
            elif self.structure[pos] == "<" and (m := BR.match(self.structure, pos, end)):
                breaks.append((m.start(), m.end())); pos = m.end()
            else: pos += 1
        boundaries = [start] + [b for a, b in breaks]
        ends = [a for a, b in breaks] + [end]
        for a, b in zip(boundaries, ends):
            a, b = self.trim(a, b)
            if a == b:
                continue
            raw = self.text[a:b]
            if re.fullmatch(r"[-_]{3,}|<br\s*/?>", raw, re.I):
                # Handled by content as a context boundary.
                continue
            if SPEECH.match(raw):
                flow.append(self.node(a, b, "speech", scene, branch))
            elif raw.startswith(("[[File:", "[[file:", "[[文件:", "[[图像:")):
                self.issue("non_dialogue_media", a, b, scene)
            elif re.match(r"^[:;]\s*", raw) or raw.startswith("{{颜色"):
                flow.append(self.node(a, b, "environment", scene, branch))
            else:
                flow.append(self.barrier(a, b, scene, branch, "unclassified_plot_text"))
        return flow

    def content(self, start, end, scene, branch, depth=0):
        if self.depth > 60:
            return [self.barrier(start, end, scene, branch, "nesting_limit")]
        self.depth += 1
        try:
            return self._content(start, end, scene, branch)
        finally:
            self.depth -= 1

    def _content(self, start, end, scene, branch):
        flow, pos = [], start
        while pos < end:
            while pos < end and self.text[pos].isspace(): pos += 1
            if pos >= end: break
            protected = self.protected_by_start.get(pos)
            if protected is not None:
                kind, stop, closed = protected
                stop = min(stop, end)
                if not closed:
                    flow.append(self.node(pos, end, "annotation", scene, branch,
                                          ("incomplete_" + kind,), "unresolved")); break
                if kind == "nowiki":
                    flow.append(self.barrier(pos, stop, scene, branch, "disabled_nowiki"))
                pos = stop; continue
            heading = HEADING.match(self.structure, pos, end)
            if heading is not None:
                # Container bodies do not interpret a second heading hierarchy.
                # Restrict before visiting descendants so detached containers or
                # folds cannot escape an unsupported heading's scope.
                scene["status"] = _stricter_status(scene["status"], "unresolved")
                if "nested_heading_requires_review" not in scene["quality_flags"]:
                    scene["quality_flags"].append("nested_heading_requires_review")
                flow.append(self.barrier(pos, heading.end(), scene, branch, "nested_heading_requires_review"))
                pos = heading.end(); continue
            if self.text.startswith("<tabber", pos):
                close = self.structure.find("</tabber>", pos, end)
                if close < 0:
                    flow.append(self.barrier(pos, end, scene, branch, "incomplete_tabber")); break
                stop = close + len("</tabber>")
                item = self.tabber(pos, stop, scene, branch)
                if item is not None: flow.append(item)
                pos = stop; continue
            if self.text.startswith("{{", pos):
                try:
                    template = parse_template(self.text, pos, end)
                except MarkupError as error:
                    flow.append(self.barrier(pos, end, scene, branch, str(error))); break
                name = template.name
                if name == "剧情选项": flow.append(self.choice(template, scene, branch))
                elif name in {"折叠", "折叠框"}:
                    if not self.folded(template, scene, branch):
                        flow.append(self.barrier(pos, template.end, scene, branch, "unsupported_fold"))
                    else:
                        # Opening optional material is also a merge/context boundary.
                        flow.append(self.node(pos, template.end, "annotation", scene, branch,
                                              ("optional_dialogue_boundary",), "excluded"))
                elif name == "人物对话": flow.append(self.node(pos, template.end, "person_template", scene, branch))
                elif name == "任务描述": flow.append(self.node(pos, template.end, "task_description", scene, branch,
                                                           ("task_description_requires_review",), "unresolved"))
                elif name == "#tag:tabber":
                    item = self.tabber(pos, template.end, scene, branch, True)
                    if item is not None: flow.append(item)
                elif name == "剧情":
                    self.plot_template(template, branch, scene["status"])
                    flow.append(self.barrier(pos, template.end, scene, branch, "nested_plot_container"))
                elif name in {"颜色", "注音", "黑幕"}:
                    flow.append(self.node(pos, template.end, "environment", scene, branch))
                elif name.startswith("#info:") or name in {"提示", "提示消息"}:
                    flow.append(self.node(pos, template.end, "annotation", scene, branch, ("wiki_annotation",), "excluded"))
                else: flow.append(self.barrier(pos, template.end, scene, branch, "unknown_plot_template:" + name))
                pos = template.end; continue
            line_end = self.text.find("\n", pos, end)
            line_end = end if line_end < 0 else line_end
            # Comments may span lines. Nowiki instead ends this unit and becomes
            # a barrier, so visible material on either side is never bridged.
            scan, inline_nowiki = pos, None
            while scan < line_end:
                inline = self.structure.find("{{", scan, line_end)
                protected = self.next_protected(scan, line_end)
                if protected is not None and (inline < 0 or protected[0] < inline):
                    begin, kind, stop, closed = protected
                    if kind == "nowiki":
                        # A partial prefix is not a complete training utterance.
                        # Quarantine its whole source unit through the region.
                        next_line = self.text.find("\n", stop, end)
                        line_end = end if next_line < 0 else next_line
                        inline_nowiki = closed
                        break
                    if not closed:
                        line_end = end
                        break
                    if stop > line_end:
                        next_line = self.text.find("\n", stop, end)
                        line_end = end if next_line < 0 else next_line
                    scan = stop
                    continue
                if inline < 0: break
                try:
                    t = parse_template(self.text, inline, end)
                except MarkupError:
                    break
                if t.name in {"剧情选项", "人物对话", "折叠", "折叠框", "#tag:tabber", "剧情", "任务描述"}:
                    line_end = inline
                    break
                if t.end > line_end:
                    next_line = self.text.find("\n", t.end, end)
                    line_end = end if next_line < 0 else next_line
                scan = t.end
            if inline_nowiki is not None:
                if inline_nowiki:
                    flow.append(self.barrier(pos, line_end, scene, branch, "disabled_nowiki"))
                else:
                    flow.append(self.node(pos, line_end, "annotation", scene, branch,
                                          ("incomplete_nowiki",), "unresolved"))
            elif re.fullmatch(r"\s*-{3,}\s*", self.text[pos:line_end]):
                flow.append(self.node(pos, line_end, "annotation", scene, branch, ("scene_separator",), "excluded"))
            else:
                flow.extend(self.plain(pos, line_end, scene, branch))
            pos = line_end + (1 if line_end < end and self.text[line_end] == "\n" else 0)
        return flow

    def plot_template(self, template, inherited_branch=(), inherited_status="resolved"):
        params = {p.key: p for p in template.params}
        for p in template.params:
            if not re.fullmatch(r"内容\d+(?:\.\d+)?", p.key): continue
            suffix = p.key[2:]
            title_param = params.get("段落名称" + suffix)
            if not self.text[p.start:p.end].strip(): continue
            scene = self.parameter_scene(title_param, "剧情段落" + suffix, "未解析剧情段落" + suffix,
                                         p.start, p.end)
            chapter_param = params.get("章节名称" + suffix.split(".")[0])
            if chapter_param:
                chapter_status = _title_status(self.text[chapter_param.start:chapter_param.end])
                if chapter_status != "resolved":
                    scene["status"] = _stricter_status(scene["status"], chapter_status)
                    scene["quality_flags"].append("inherited_chapter_restriction")
            if inherited_branch:
                scene["inherited_branch_path"] = list(inherited_branch)
                scene["quality_flags"].append("conditional_plot_container")
                if scene["status"] == "resolved": scene["status"] = "unresolved"
            if inherited_status != "resolved":
                scene["status"] = _stricter_status(scene["status"], inherited_status)
                scene["quality_flags"].append("inherited_scene_restriction")
            scene["flow"] = self.content(p.start, p.end, scene, inherited_branch)

    def run(self):
        # Extract top-level plot containers without mistaking nested templates for
        # new independent scenes. Normal sections are handled separately below.
        pos, containers, template_spans = 0, [], []
        while pos < len(self.text):
            start = self.structure.find("{{", pos)
            if start < 0: break
            try: template = parse_template(self.text, start)
            except MarkupError as error:
                self.issue(str(error), start, len(self.text)); break
            if template.name == "剧情":
                containers.append(template)
            template_spans.append((template.start, template.end))
            pos = template.end
        headings = [m for m in HEADING.finditer(self.structure)
                    if not any(a <= m.start() < b for a, b in template_spans)]
        # The mask finds boundaries only. Title semantics still come from raw
        # source so an inline comment cannot split a private/conditional phrase.
        heading_titles = [self.text[m.start(2):m.end(2)].strip() for m in headings]
        # A child heading does not reset a parent perspective or condition.
        # Popping same-level ancestors restores the surrounding public scope.
        stack, heading_statuses, non_plot_scopes, visible_titles = [], [], [], []
        for heading, title in zip(headings, heading_titles):
            level = len(heading[1])
            while stack and stack[-1][0] >= level:
                stack.pop()
            try:
                visible = display(title)
            except MarkupError:
                visible = title
            visible_titles.append(visible)
            stack.append((level, _title_status(title), bool(NON_PLOT_HEADING.search(visible))))
            heading_statuses.append(_stricter_status(*(status for _, status, _ in stack)))
            non_plot_scopes.append(any(non_plot for _, _, non_plot in stack))
        # Plot containers are still extracted first for stable output ordering,
        # but their enclosing heading ancestry is now known before extraction.
        heading_index = 0
        inherited_status = "resolved"
        in_non_plot = False
        for template in containers:
            while heading_index < len(headings) and headings[heading_index].start() < template.start:
                inherited_status = heading_statuses[heading_index]
                in_non_plot = non_plot_scopes[heading_index]
                heading_index += 1
            if in_non_plot:
                self.issue("non_plot_section", template.start, template.end)
                continue
            self.plot_template(template, inherited_status=inherited_status)
        active, root_level = False, None
        for i, heading in enumerate(headings):
            level, title = len(heading[1]), heading_titles[i]
            if non_plot_scopes[i]:
                continue
            if PLOT_HEADING.match(visible_titles[i]):
                active, root_level = True, level
            elif active and level <= root_level:
                active = False
            if not active: continue
            start = heading.end()
            end = headings[i + 1].start() if i + 1 < len(headings) else len(self.text)
            if not self.text[start:end].strip(): continue
            scene = self.scene(title, start, end)
            if heading_statuses[i] != "resolved":
                scene["status"] = _stricter_status(scene["status"], heading_statuses[i])
                scene["quality_flags"].append("inherited_heading_restriction")
            # Containers already processed above are not parsed a second time.
            if any(t.start < end and t.end > start for t in containers):
                self.issue("overlapping_plot_container", start, end, scene)
                scene["status"] = _stricter_status(scene["status"], "unresolved")
                continue
            scene["flow"] = self.content(start, end, scene, ())
        self.split_explicit_boundaries()
        if not self.scenes:
            self.issue("no_supported_plot_container", 0, len(self.text))
        return {"nodes": self.nodes, "scenes": self.scenes, "issues": self.issues}

    def split_explicit_boundaries(self):
        """Known separators start independent scenes; unknowns remain barriers."""
        scenes = []
        for scene in self.scenes:
            groups, flow, start = [], [], scene["source"]["span"][0]
            for item in scene["flow"]:
                node = self.node_index.get(item) if isinstance(item, str) else None
                if node and set(node["quality_flags"]) & {"scene_separator", "optional_dialogue_boundary"}:
                    a, b = node["source"]["span"]
                    if flow: groups.append((start, a, flow))
                    flow, start = [], b
                else:
                    flow.append(item)
            if flow: groups.append((start, scene["source"]["span"][1], flow))
            if len(groups) == 1 and groups[0][2] == scene["flow"]:
                scenes.append(scene)
                continue
            if not groups:
                # Keep empty/blocked scenes in the inventory rather than hiding them.
                scene["flow"] = []
                scenes.append(scene)
                continue
            for index, (a, b, flow) in enumerate(groups):
                part = {**scene, "source": self.source(a, b, "scene"), "flow": flow,
                        "scene_group_id": scene["scene_id"],
                        "quality_flags": sorted(set(scene["quality_flags"] + ["explicit_boundary_segment"]))}
                if index:
                    part["scene_id"] = stable_id("scene", self.page["raw_file"], a, scene["title"])
                def assign(items):
                    for item in items:
                        if isinstance(item, str):
                            self.node_index[item]["scene_id"] = part["scene_id"]
                        else:
                            for option in item["options"]:
                                if option["node_id"] is not None:
                                    self.node_index[option["node_id"]]["scene_id"] = part["scene_id"]
                                assign(option["flow"])
                assign(flow)
                scenes.append(part)
        self.scenes = scenes


def parse_page(wikitext, page):
    return _Parser(wikitext, page).run()
