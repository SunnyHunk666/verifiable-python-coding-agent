"""LLM 配置管理 — 从 config.yaml 加载多供应商配置。

支持两种模式：
1. YAML 配置文件模式（推荐）：项目根目录放置 config.yaml
2. Legacy 环境变量模式（向后兼容）：OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL_ID

配置查找优先级（找到即停止）：
1. 环境变量 LLM_CONFIG_PATH
2. 当前工作目录下的 config.yaml
3. 项目根目录（core/../）下的 config.yaml
4. Fallback — 从 OPENAI_* 环境变量构建 legacy 配置
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# ---------------------------------------------------------------------------
# 配置文件查找
# ---------------------------------------------------------------------------

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _find_config_file() -> Path | None:
    """按优先级查找 config.yaml，找不到则返回 None。"""
    # 1. 环境变量指定
    env_path = os.environ.get("LLM_CONFIG_PATH")
    if env_path:
        candidate = Path(env_path)
        if candidate.exists():
            return candidate

    # 2. 当前工作目录
    cwd_config = Path.cwd() / "config.yaml"
    if cwd_config.exists():
        return cwd_config

    # 3. 项目根目录
    project_config = _PROJECT_ROOT / "config.yaml"
    if project_config.exists():
        return project_config

    return None


# ---------------------------------------------------------------------------
# 环境变量插值
# ---------------------------------------------------------------------------

_ENV_VAR_RE = re.compile(r"\$\{(\w+)(?::([^}]*))?\}")


def _resolve_env_vars(value: str) -> str:
    """解析字符串中的 ${VAR} 或 ${VAR:default} 占位符。"""
    def _replacer(match: re.Match) -> str:
        var_name = match.group(1)
        default = match.group(2)
        return os.environ.get(var_name, default if default is not None else "")

    return _ENV_VAR_RE.sub(_replacer, value)


# ---------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------

@dataclass
class ProviderConfig:
    """单个 LLM 供应商的配置。"""

    name: str                                    # 供应商标识（如 "deepseek"）
    kind: str                                    # "openai-compatible" | "openai-responses" | "anthropic"
    base_url: str                                # API 地址
    api_key: str                                 # 解析后的 API Key
    models: list[str] = field(default_factory=list)  # 可用模型列表
    extra: dict[str, Any] = field(default_factory=dict)  # 其他参数透传
    # 价格 (每百万 token, USD), 用于成本估算
    input_price_per_1m: float = 0.0
    output_price_per_1m: float = 0.0

    def resolve_model(self, model: str | None = None) -> str:
        """解析实际使用的模型名：显式传入 > 列表第一个 > 报错。"""
        if model:
            return model
        if self.models:
            return self.models[0]
        raise ValueError(f"Provider '{self.name}': 未配置 models 列表且未指定 model。")

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        """估算单次调用成本（USD）。"""
        if self.input_price_per_1m <= 0 and self.output_price_per_1m <= 0:
            return 0.0
        return (
            prompt_tokens / 1_000_000 * self.input_price_per_1m
            + completion_tokens / 1_000_000 * self.output_price_per_1m
        )


@dataclass
class TierConfig:
    """单个模型分级的配置 — provider + model 组合。"""

    provider: str
    model: str


@dataclass
class LLMConfig:
    """完整的 LLM 配置。"""

    default_provider: str
    default_model: str
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    tiers: dict[str, TierConfig] = field(default_factory=dict)

    # ------------------------------------------------------------------
    # 工厂方法
    # ------------------------------------------------------------------

    @classmethod
    def from_yaml(cls, path: str | Path | None = None) -> LLMConfig:
        """从 YAML 文件加载配置；找不到文件则回退到 legacy 模式。"""
        config_path = path or _find_config_file()
        if config_path is None:
            return cls._apply_env_overrides(cls._from_legacy_env())

        raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
        return cls._apply_env_overrides(cls._parse(raw))

    @classmethod
    def _apply_env_overrides(cls, config: "LLMConfig") -> "LLMConfig":
        """用环境变量覆盖模型选择（评测时锁定同一个模型）。

        OPENCLAW_LLM_MODEL：同时覆盖 default 与 primary 两级。
        存在的理由：对比评测要求两臂跑**同一个**模型，而供应商的
        降级链会在主模型故障时静默换模型 —— 那样两臂可能实际用的是
        不同模型，差值就没有意义了。用环境变量锁定，不改用户的 config.yaml。
        """
        model = os.environ.get("OPENCLAW_LLM_MODEL", "").strip()
        if model:
            config.default_model = model
            if "primary" in config.tiers:
                config.tiers["primary"].model = model
        return config

    @classmethod
    def _from_legacy_env(cls) -> LLMConfig:
        """从 OPENAI_* 环境变量构建 legacy 配置（向后兼容）。"""
        api_key = os.environ.get("OPENAI_API_KEY", "")
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        model = os.environ.get("OPENAI_MODEL_ID", "kimi-k2.5")

        provider = ProviderConfig(
            name="legacy",
            kind="openai-compatible",
            base_url=base_url,
            api_key=api_key,
            models=[model],
        )
        return cls(
            default_provider="legacy",
            default_model=model,
            providers={"legacy": provider},
        )

    @classmethod
    def _parse(cls, raw: dict[str, Any]) -> LLMConfig:
        """解析 YAML 字典为 LLMConfig。"""
        llm_section = raw.get("llm", raw)  # 兼容有/无 llm: 顶层 key
        default = llm_section.get("default", {})
        providers_raw = llm_section.get("providers", {})

        providers: dict[str, ProviderConfig] = {}
        for name, pdata in providers_raw.items():
            kind = pdata.get("kind", "openai-compatible")
            base_url = _resolve_env_vars(pdata.get("base_url", ""))
            api_key_env = pdata.get("api_key_env", "")
            api_key_raw = pdata.get("api_key", "")

            # API Key 解析优先级：api_key 字段 > api_key_env 环境变量
            api_key = _resolve_env_vars(api_key_raw) if api_key_raw else ""
            if not api_key and api_key_env:
                api_key = os.environ.get(api_key_env, "")
            # 旧配置默认回退到 OPENAI_API_KEY；使用独立凭据的供应商可关闭回退。
            if not api_key and pdata.get("allow_legacy_api_key", True):
                api_key = os.environ.get("OPENAI_API_KEY", "")

            models = pdata.get("models", [])

            # 价格（每百万 token, USD），用于成本估算
            input_price = float(pdata.get("input_price_per_1m", 0.0))
            output_price = float(pdata.get("output_price_per_1m", 0.0))

            # 收集 extra 字段
            known_keys = {"kind", "base_url", "api_key_env", "api_key", "allow_legacy_api_key", "models"}
            extra = {k: v for k, v in pdata.items() if k not in known_keys}

            providers[name] = ProviderConfig(
                name=name,
                kind=kind,
                base_url=base_url,
                api_key=api_key,
                models=models,
                extra=extra,
                input_price_per_1m=input_price,
                output_price_per_1m=output_price,
            )

        if not providers:
            raise ValueError("config.yaml 中未定义任何 providers。")

        default_provider = default.get("provider", next(iter(providers)))
        if default_provider not in providers:
            raise ValueError(
                f"默认供应商 '{default_provider}' 在 providers 中不存在。"
                f"可用的供应商：{', '.join(providers)}"
            )

        default_model = default.get("model", providers[default_provider].models[0] if providers[default_provider].models else "")

        # ---- 解析 tiers ----
        tiers: dict[str, TierConfig] = {}
        tiers_raw = llm_section.get("tiers", {})
        if tiers_raw:
            for tier_name, tdata in tiers_raw.items():
                tp = tdata.get("provider", default_provider)
                tm = tdata.get("model", default_model)
                if tp not in providers:
                    print(f"[Config] Warning: tier '{tier_name}' 指定了未知供应商 '{tp}'，回退到 '{default_provider}'")
                    tp = default_provider
                tiers[tier_name] = TierConfig(provider=tp, model=tm)

        return cls(
            default_provider=default_provider,
            default_model=default_model,
            providers=providers,
            tiers=tiers,
        )

    # ------------------------------------------------------------------
    # 便捷方法
    # ------------------------------------------------------------------

    def get_provider(self, name: str | None = None) -> ProviderConfig:
        """获取指定供应商配置；name 为 None 时返回默认供应商。"""
        key = name or self.default_provider
        if key not in self.providers:
            available = ", ".join(self.providers)
            raise KeyError(f"供应商 '{key}' 未配置。可用的供应商：{available}")
        return self.providers[key]

    def resolve(self, provider: str | None = None, model: str | None = None) -> tuple[ProviderConfig, str]:
        """一步解析 provider + model，返回 (ProviderConfig, resolved_model)。"""
        p = self.get_provider(provider)
        m = model or self.default_model
        m = p.resolve_model(m)
        return p, m

    def resolve_tier(self, tier: str | None) -> tuple[ProviderConfig, str]:
        """根据 tier 名称解析 provider + model。

        Args:
            tier: "primary" | "utility" | None
                  None → 使用 default provider + default model
                  未知 tier → 回退到默认

        Returns:
            (ProviderConfig, resolved_model)
        """
        tc = self.tiers.get(tier) if tier else None
        provider_name = tc.provider if tc else self.default_provider
        model_name = tc.model if tc else self.default_model
        p = self.get_provider(provider_name)
        m = p.resolve_model(model_name)
        return p, m


# ---------------------------------------------------------------------------
# 模块级单例（懒加载）
# ---------------------------------------------------------------------------

_config: LLMConfig | None = None


def get_config(reload: bool = False) -> LLMConfig:
    """获取全局 LLM 配置单例。"""
    global _config
    if _config is None or reload:
        _config = LLMConfig.from_yaml()
    return _config
