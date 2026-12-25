import pytest


class TestAskUserWiring:
    """装配正确性 —— 与 run_tests 同一组坑：造出来 ≠ 模型用得上。"""

    @pytest.fixture
    def runtime(self, tmp_path):
        from agent.create_agent import _build_agent
        return _build_agent(tmp_path, tmp_path)

    def test_visible_to_llm(self, runtime):
        """注册进 executor 不够 —— 还要进 shared["tools"]，否则 LLM 看不见。"""
        from core.node import shared
        names = [t["function"]["name"] for t in shared["tools"]]
        assert "ask_user" in names, f"LLM 看不到 ask_user: {names}"

    def test_executable(self, runtime):
        assert "ask_user" in runtime.executor.tool_map

    def test_counter_survives_shared_clear(self, runtime):
        """shared.clear() 会抹掉 clear 之前写进去的一切（踩过的坑）。"""
        from core.node import shared
        assert shared.get("_ask_counter") is not None
        assert isinstance(shared["_ask_counter"], dict)
