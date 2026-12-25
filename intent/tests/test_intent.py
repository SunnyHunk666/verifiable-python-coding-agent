"""Tests for code, action, ambiguity and negation detection in user input."""

from __future__ import annotations

import pytest

from intent.signals import IntentSignals, detect

# 评审人场景里的那段代码 —— 反复用到，提出来
BARE_CODE = "def add(a, b):\n    return a - b"


# ===========================================================================
# 1. 代码检测
# ===========================================================================

class TestCodeDetection:
    def test_fenced_code_block(self):
        sig = detect("```python\nx = 1\n```")
        assert sig.has_code and sig.code_kind == "fenced"

    def test_bare_python(self):
        assert detect(BARE_CODE).has_code

    def test_standalone_assignment_is_code(self):
        assert detect("x = 1").code_only
        assert not detect("这里的 x = 1 是什么意思？").code_only

    def test_plain_chinese_is_not_code(self):
        assert not detect("你好，帮我看看这个项目").has_code

    def test_short_english_is_not_code(self):
        assert not detect("hello there").has_code

    def test_js_code_detected(self):
        assert detect("function f() {\n  return 1;\n}").has_code

    def test_prose_with_punctuation_is_not_code(self):
        """普通中文句子带句号、逗号，不该被当成代码。"""
        assert not detect("你好，请问这个怎么用？\n谢谢！").has_code


class TestSignalDefaults:
    def test_blank_signals_are_inert(self):
        """没有任何信号时必须是完全中性的 —— 不得凭默认值做出判断。"""
        sig = IntentSignals()
        assert not sig.has_code
        assert not sig.ambiguous
        assert sig.action == ""
        assert sig.hint() == ""


# ===========================================================================
# 2. 动作识别
# ===========================================================================

class TestActionDetection:
    def test_fix_verb(self):
        assert detect(BARE_CODE + "\n帮我修一下").action == "fix"

    def test_write_verb(self):
        assert detect(BARE_CODE + "\n再加个函数").action == "write"

    def test_explain_verb(self):
        assert detect("解释一下这段").action == "explain"

    def test_english_fix(self):
        assert detect("please fix this bug").action == "fix"

    def test_question_with_action_word_is_explain(self):
        """**踩过的坑**：'为什么这里报错了？' 带 fix 词表里的 '报错'，
        但它是在提问，不是在下令修改。

        误判方向不对称：把提问当修改 = 擅自改文件（不可逆）；
        把修改当提问 = 多问一句（可逆）。所以要偏向后者。
        """
        sig = detect("为什么这里报错了？")
        assert sig.action == "explain", f"疑问句里的动作词不算指令: {sig.action}"

    def test_question_without_question_mark_is_still_a_question(self):
        """**踩过的坑**：「这个报错是什么意思：TypeError...」没有问号，
        却命中了 fix 词表的「报错」—— 被当成下令修改。

        中文疑问不一定带问号。这里把「什么意思/为什么/怎么/是否」
        这类句式也算成提问，否则 fix 词条会抢先。
        """
        sig = detect("这个报错是什么意思：TypeError: NoneType is not callable")
        assert sig.has_question
        assert sig.action == "explain"

    def test_bu_verb_is_write(self):
        """「补一个测试」是最常见的写请求之一，之前漏在词表外。"""
        assert detect("帮我补一个单元测试").action == "write"

    def test_code_identifiers_do_not_trigger_verbs(self):
        """**踩过的坑**：`def add(a, b)` 里的 add 命中 write 词表，
        把一段裸代码判成「用户要求新增代码」—— 恰好把最该判歧义的
        输入判反了。代码里的标识符不是用户在说话。
        """
        sig = detect(BARE_CODE)
        assert sig.action == "", f"代码标识符不该触发动作词: {sig.matched}"

    def test_no_action_in_plain_chat(self):
        assert detect("你好").action == ""


# ===========================================================================
# 2b. 词边界 —— 修「子串过度触发」
# ===========================================================================

class TestWordBoundaries:
    """词表原来是裸子串匹配：`"add" in "address"` 为 True。

    最要命的是它落进 write —— 一段裸代码旁边只要有 `address`/`padding`
    这种词，就会被判成「用户要求新增代码」，正好是不可逆的那个方向。
    """

    def test_address_does_not_trigger_add(self):
        sig = detect(BARE_CODE + "\n这段代码的 address 字段有问题")
        assert sig.action != "write", f"'address' 不该命中 'add': {sig.matched}"

    def test_padding_does_not_trigger_add(self):
        assert detect(BARE_CODE + "\n这个 padding 太大了").action != "write"

    def test_english_word_inside_chinese_still_matches(self):
        """**加了边界最容易踩的坑**：`\\b` 默认只认 [a-zA-Z0-9_]，
        汉字不算 word char —— 但那是**边界**的问题，不是**匹配**的问题。

        这里要确认的是：英文词夹在中文里（无空格分隔）仍然命中。
        如果哪天有人"顺手"给整条输入做了中文分词或加了别的预处理，
        这条会先炸。
        """
        sig = detect("帮我 fix 一下" + BARE_CODE)
        assert sig.action == "fix", f"中文里的英文词该命中: {sig.matched}"

    def test_prefix_does_not_trigger_fix(self):
        assert detect("这个 prefix 是什么意思").action != "fix"

    def test_building_still_matches_build(self):
        """边界不能把正常变形也拦掉 —— 这是加边界的常见误伤。"""
        assert detect(BARE_CODE + "\n我想 build 一下").action == "write"

    def test_inflections_still_match(self):
        """漏检方向：`\\bfix\\b` 匹配不上 'fixed'/'fixes'，
        而它们恰恰是最常见的说法。必须靠变形表补回来。
        """
        assert detect("please fix this").action == "fix"
        assert detect("please fixed the bug").action == "fix"
        assert detect("this fails often").action == "fix"
        assert detect("please implement it").action == "write"
        assert detect("implemented already").action == "write"

    def test_known_limit_question_without_explain_verb(self):
        """**已知限制，不是期望行为。**

        疑问优先只在命中 explain 词表时才生效。问句里若没有
        "为什么/怎么/解释"这类词，就漏到 fix/write 词表去取动作 ——
        `这段代码怎么优化？` 判成 write 是同一个根因。

        方向上是偏危险的（把提问当成指令）。修法是让「有问号」本身
        就能压过 fix/write，但那会牺牲 `能帮我改成异步的吗？` 这类
        真指令的识别，需要单独权衡 —— 所以先锁住现状，不假装没问题。
        """
        assert detect("it is fixed now?").action == "fix"

    def test_english_verbs_still_match_anywhere(self):
        """中文词表一条都不能因为这次改动漏掉。"""
        for text, want in [("修一下", "fix"), ("加个函数", "write"),
                           ("解释一下", "explain")]:
            assert detect(text).action == want, text

    def test_actual_bug_report_still_works(self):
        """加边界不能把真正该修的场景一起拦掉。"""
        sig = detect(BARE_CODE + "\n有个 bug，帮我修")
        assert sig.action == "fix"
        assert not sig.ambiguous


# ===========================================================================
# 3. 歧义判据 —— 最重要的一组
# ===========================================================================

class TestAmbiguity:
    """「用户发一段代码什么都没说」该怎么判。

    这不是意图识别问题，是**信息缺失**问题：任何猜测都可能是错的，
    而改代码不可逆。
    """

    def test_bare_code_alone_is_ambiguous(self):
        """核心用例 —— 评审人追问的那个场景。"""
        assert detect(BARE_CODE).ambiguous

    def test_fenced_code_alone_is_ambiguous(self):
        assert detect("```python\nx = 1\ny = 2\n```").ambiguous

    def test_code_with_question_is_not_ambiguous(self):
        """有问号 = 在提问 = 信息够（回答即可，本就不该改代码）。"""
        assert not detect(BARE_CODE + "\n这段有什么问题？").ambiguous

    def test_code_with_fix_is_not_ambiguous(self):
        assert not detect(BARE_CODE + "\n帮我修").ambiguous

    def test_code_with_write_is_not_ambiguous(self):
        assert not detect(BARE_CODE + "\n再加个函数").ambiguous

    def test_plain_chat_is_not_ambiguous(self):
        """没代码就谈不上「要不要改代码」的歧义。"""
        assert not detect("你好").ambiguous

    def test_hint_explains_then_offers_help_for_concrete_problems(self):
        hint = detect(BARE_CODE).hint()
        assert all(term in hint for term in ("解释", "触发条件", "实际后果", "是否需要帮忙修改", "代码正常"))

    @pytest.mark.parametrize("text", ["print(1 / 0)", "logger.info('fix b.py')",
                                      "if n > 2:\n    print(n)", "```python\ndef f("])
    def test_snippet_without_instruction(self, text):
        result = detect(text)
        assert result.code_only and not result.action

    @pytest.mark.parametrize("text", ["```python\n  \n```", "修一下\n" + BARE_CODE, "今天天气怎么样"])
    def test_not_just_code(self, text):
        assert not detect(text).code_only

    def test_hint_states_the_evidence(self):
        """提示要给证据，让模型（和人）能复核判据。"""
        hint = detect(BARE_CODE).hint()
        assert "依据" in hint

    def test_non_ambiguous_code_has_no_ask_user_hint(self):
        assert "ask_user" not in detect(BARE_CODE + "\n帮我修").hint()

    def test_fix_hint_mentions_minimal_change(self):
        """修代码时提示最小改动，避免顺手重构。"""
        assert "最小改动" in detect(BARE_CODE + "\n帮我修").hint()

    def test_question_hint_says_dont_edit(self):
        hint = detect(BARE_CODE + "\n这段有什么问题？").hint()
        assert "不要主动修改" in hint or "不要" in hint

    def test_plain_chat_hint_is_empty(self):
        """普通对话不该被塞任何系统提示 —— 那是噪声。"""
        assert detect("你好").hint() == ""

    def test_detect_never_raises(self):
        """检测是旁路能力，坏了也不能让用户发不出消息。"""
        for weird in (None, "", "\x00", "```", "def " * 500):
            detect(weird)   # 不抛异常即通过


# ===========================================================================
# 4. ask_user
# ===========================================================================

class TestSpanAndNegation:
    """P0：把「在整段字符串上做子串匹配」换成带类型的 span + 子句事实。"""

    def test_negated_action_is_not_an_action(self):
        for text in ("别改任何文件", "不用改代码", "请勿修改配置"):
            sig = detect(text)
            assert sig.negated, text
            assert sig.action == "", text

    def test_mixed_negation_keeps_positive_clause(self):
        sig = detect("其他文件不用改，只改 pkg/parser.py")

        assert sig.negated is False
        assert sig.action == "fix"
        assert any("pkg/parser.py" in clause for clause in sig.positive_clauses)

    def test_homographs_do_not_trigger_actions(self):
        for text in ("改天再说", "这个装修方案", "他在描写", "我去修车", "增删改查"):
            assert detect(text).action == "", text

    def test_inline_code_can_be_target_but_not_instruction(self):
        sig = detect("把 `parse` 改成异步的")

        assert sig.action == "fix"
        assert "`parse`" in "".join(sig.positive_clauses)

    def test_quoted_block_is_data_not_instruction(self):
        sig = detect("> 修一下 pkg/mod.py")

        assert sig.quoted_only is True
        assert sig.action == ""

    def test_unclosed_fence_consumes_rest_as_code(self):
        sig = detect("```python\nprint(1)\n修一下")

        assert sig.code_kind == "fenced"
        assert "未闭合" in "、".join(sig.matched)

    def test_english_identifier_in_chinese_sentence_is_ignored(self):
        """「代码里的 add 函数不用改」里的 add 是标识符，不是 write。"""
        sig = detect("代码里的 add 函数不用改")

        assert sig.action == ""
        assert sig.negated is True

    def test_identifier_call_is_not_an_instruction(self):
        assert detect("the add() helper is unused").action == ""

    def test_progressive_statement_is_not_an_instruction(self):
        assert detect("我在写作业").action == ""

    def test_completed_aspect_is_not_an_instruction(self):
        assert detect("我刚才改过一版了").action == ""

    def test_description_with_degree_adverb_is_not_an_instruction(self):
        assert detect("README 里的说明写得挺清楚").action != "fix"

    def test_imperative_with_complement_is_still_an_instruction(self):
        assert detect("把 README 改得简洁一点").action == "fix"
