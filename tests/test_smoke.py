import tomllib
from pathlib import Path


def test_plugin_manifest_exists() -> None:
    root = Path(__file__).resolve().parents[1]
    manifest = root / "plugin.toml"
    assert manifest.is_file()
    text = manifest.read_text(encoding="utf-8")
    assert 'id = "companion_reviewer"' in text
    assert 'entry = "plugin.plugins.companion_reviewer:CompanionReviewerPlugin"' in text


def test_declares_conversations_read_permission() -> None:
    """review_recent 直读最近对话，清单按声明约定登记 conversations:read。"""
    root = Path(__file__).resolve().parents[1]
    manifest = root / "plugin.toml"
    with manifest.open("rb") as fh:
        data = tomllib.load(fh)
    ask = data.get("permissions", {}).get("ask", {})
    permission = "plugin_sdk.main_agent.conversations:read"
    assert permission in ask
    assert ask[permission].get("reason", {}).get("zh-CN")


def test_declares_memory_read_permission() -> None:
    """未传角色卡时自读本角色 private persona，清单按声明约定登记 memory:read。"""
    root = Path(__file__).resolve().parents[1]
    manifest = root / "plugin.toml"
    with manifest.open("rb") as fh:
        data = tomllib.load(fh)
    ask = data.get("permissions", {}).get("ask", {})
    permission = "plugin_sdk.main_agent.memory:read"
    assert permission in ask
    assert ask[permission].get("reason", {}).get("zh-CN")
