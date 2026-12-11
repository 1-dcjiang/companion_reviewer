import importlib.util
import inspect
import tomllib
from pathlib import Path
from typing import Any

_META_ATTR = "__neko_event_meta__"


def _entry_metas() -> dict[str, Any]:
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("companion_reviewer", root / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    metas: dict[str, Any] = {}
    for _name, method in inspect.getmembers(mod.CompanionReviewerPlugin, inspect.isfunction):
        meta = getattr(method, _META_ATTR, None)
        if meta is not None and getattr(meta, "event_type", None) == "plugin_entry":
            metas[meta.id] = meta
    return metas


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


def test_destructive_entries_agent_hidden() -> None:
    """删除 / 清理入口对 Agent（喵能力、使魔）隐藏，面板与其他插件仍可调。"""
    metas = _entry_metas()
    hidden = {"delete_record", "purge_anchor"}
    for entry_id in hidden:
        assert metas[entry_id].metadata.get("agent_hidden") is True
    for entry_id, meta in metas.items():
        if entry_id in hidden:
            continue
        assert meta.metadata.get("agent_hidden") is not True
