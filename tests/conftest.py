"""测试环境兜底：CI 的干净检出里没有 `.env`，但多数用例默认「模型已配置」。

这里给三个模型配置键一套占位值，让 `settings.model_ready` 恒为真；
需要「未配置」场景的用例自己 `delenv`（见 test_easycode_core.py）或置空覆盖。
"""
import pytest


@pytest.fixture(autouse=True)
def _placeholder_model_config(monkeypatch):
    monkeypatch.setenv("EASYCODE_MODEL", "easy-model")
    monkeypatch.setenv("EASYCODE_BASE_URL", "https://easy.invalid/v1")
    monkeypatch.setenv("EASYCODE_API_KEY", "easy-key")
