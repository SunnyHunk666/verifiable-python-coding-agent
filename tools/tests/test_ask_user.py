class TestAskUser:
    """ask_user 工具本身的行为。

    全部走 monkeypatch 替换 agent.confirm 的进程级 `_default` ——
    它是全局单例，直接赋值会把「非交互」状态泄漏给后续测试。
    """

    @staticmethod
    def _install(monkeypatch, *, answer: str = "", interactive: bool = True,
                 raises: bool = False):
        import agent.confirm as c
        if raises:
            def boom(_req):
                raise RuntimeError("terminal gone")
            monkeypatch.setattr(c, "_default", c.Confirmer(prompt_fn=boom))
        else:
            monkeypatch.setattr(
                c, "_default",
                c.Confirmer(prompt_fn=lambda req: answer, interactive=interactive),
            )

    def _tool(self, counter=None):
        from tools.ask_user import make_ask_user_tool
        return make_ask_user_tool(counter)

    def test_answer_returned(self, monkeypatch):
        self._install(monkeypatch, answer="fix the bug")
        out = self._tool().execute(question="你想让我做什么？")
        assert "fix the bug" in out

    def test_empty_question_is_rejected(self, monkeypatch):
        self._install(monkeypatch, answer="y")
        assert "需要" in self._tool().execute(question="")

    def test_blank_question_is_rejected(self, monkeypatch):
        self._install(monkeypatch, answer="y")
        assert "需要" in self._tool().execute(question="   ")

    def test_extra_arguments_swallowed(self, monkeypatch):
        """模型会给零参/少参工具编参数，抛 TypeError 会被判死循环。"""
        self._install(monkeypatch, answer="y")
        assert self._tool().execute(question="?", bogus={"x": 1}) is not None

    def test_no_arguments_at_all(self, monkeypatch):
        """一个参数都不给也不该炸 —— 返回提示，让模型自己修正。"""
        self._install(monkeypatch, answer="y")
        assert "需要" in self._tool().execute()

    def test_is_exclusive(self, monkeypatch):
        """提问占用终端、留记录，不该和别的工具并行。"""
        self._install(monkeypatch, answer="y")
        assert self._tool().parallelism == "exclusive"

    def test_noninteractive_does_not_guess(self, monkeypatch):
        """**关键取舍**：问不到人时不能照搬 confirm_git_command 的「放行」。

        那是二次提醒，放行无害；澄清放行等于让模型继续猜 ——
        而澄清存在的全部意义就是阻止它猜。这里要求显式化不确定性。
        """
        self._install(monkeypatch, interactive=False)
        out = self._tool().execute(question="你想让我做什么？")
        assert "无法向用户提问" in out
        assert "假设" in out, "应要求显式声明假设，而不是默默选一个"
        assert "可逆" in out

    def test_prompt_failure_also_does_not_guess(self, monkeypatch):
        """回调自己抛异常时，Confirmer 会降级成 unavailable —— 同一条路。"""
        self._install(monkeypatch, raises=True)
        out = self._tool().execute(question="?")
        assert "无法向用户提问" in out

    def test_rate_limited(self, monkeypatch):
        """提问次数有上限 —— 澄清不该变成拖延。"""
        self._install(monkeypatch, answer="y")
        counter: dict = {}
        tool = self._tool(counter)
        for i in range(3):
            assert "不要再问" not in tool.execute(question=f"q{i}")
        assert "不要再问" in tool.execute(question="q4")
        assert counter["count"] == 4

    def test_no_counter_means_unlimited(self, monkeypatch):
        """不传 counter 就不限次 —— 单次对话场景用不上配额。"""
        self._install(monkeypatch, answer="y")
        tool = self._tool()
        for i in range(6):
            assert "不要再问" not in tool.execute(question=f"q{i}")

    def test_options_parsed(self):
        from tools.ask_user import _parse_options
        assert _parse_options("a, b, c") == ["a", "b", "c"]
        assert _parse_options("修，加，解释") == ["修", "加", "解释"]
        assert _parse_options("['a', 'b']") == ["a", "b"]
        assert _parse_options("") == []
        assert _parse_options(None) == []

    def test_answer_extraction(self):
        from tools.ask_user import _extract_answer
        assert _extract_answer("用户回答: 'fix it'") == "fix it"
        assert _extract_answer("用户回答: '修'") == "修"
        assert _extract_answer("") == ""
        assert _extract_answer(None) == ""
