"""Tests for skills.preloaded config integration."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from hermes_cli.skills_config import (
    _get_preloaded,
    _preloaded_add,
    _preloaded_list,
    _preloaded_remove,
    _save_preloaded,
    cmd_preloaded,
)


def _make_config(preloaded: list | None = None) -> dict:
    cfg = {"skills": {}}
    if preloaded is not None:
        cfg["skills"]["preloaded"] = preloaded
    return cfg


class TestGetPreloaded:
    def test_empty_config(self):
        assert _get_preloaded({}) == []

    def test_no_preloaded_key(self):
        assert _get_preloaded({"skills": {}}) == []

    def test_returns_preloaded_list(self):
        cfg = _make_config(["prompt-injection-defense"])
        assert _get_preloaded(cfg) == ["prompt-injection-defense"]

    def test_none_value(self):
        cfg = {"skills": {"preloaded": None}}
        assert _get_preloaded(cfg) == []


class TestSavePreloaded:
    def test_saves_sorted(self):
        cfg = _make_config()
        _save_preloaded(cfg, ["z-skill", "a-skill"])
        assert cfg["skills"]["preloaded"] == ["a-skill", "z-skill"]

    def test_overwrites_existing(self):
        cfg = _make_config(["old-skill"])
        _save_preloaded(cfg, ["new-skill"])
        assert cfg["skills"]["preloaded"] == ["new-skill"]


class TestPreloadedAdd:
    def test_adds_new_skill(self):
        cfg = _make_config([])
        added, msg = _preloaded_add(cfg, "prompt-injection-defense")
        assert added is True
        assert "Added" in msg
        assert cfg["skills"]["preloaded"] == ["prompt-injection-defense"]

    def test_does_not_add_duplicate(self):
        cfg = _make_config(["prompt-injection-defense"])
        added, msg = _preloaded_add(cfg, "prompt-injection-defense")
        assert added is False
        assert "already" in msg


class TestPreloadedRemove:
    def test_removes_existing(self):
        cfg = _make_config(["prompt-injection-defense"])
        removed, msg = _preloaded_remove(cfg, "prompt-injection-defense")
        assert removed is True
        assert "Removed" in msg
        assert cfg["skills"]["preloaded"] == []

    def test_noop_when_not_present(self):
        cfg = _make_config([])
        removed, msg = _preloaded_remove(cfg, "nonexistent")
        assert removed is False
        assert "not in" in msg


class TestPreloadedList:
    def test_empty(self):
        cfg = _make_config([])
        result = _preloaded_list(cfg)
        assert "No skills" in result

    def test_with_skills(self):
        cfg = _make_config(["prompt-injection-defense", "ponytail"])
        result = _preloaded_list(cfg)
        assert "prompt-injection-defense" in result
        assert "ponytail" in result


def test_cmd_preloaded_list(capsys):
    cfg = _make_config(["prompt-injection-defense"])
    args = MagicMock(preloaded_action="list")
    with patch("hermes_cli.skills_config.load_config", return_value=cfg):
        cmd_preloaded(args)
    captured = capsys.readouterr()
    assert "prompt-injection-defense" in captured.out


def test_cmd_preloaded_add(capsys):
    cfg = _make_config([])
    args = MagicMock(preloaded_action="add", skill="prompt-injection-defense")
    mock_cfg = MagicMock()
    mock_cfg.get.return_value = cfg.get("skills", {})
    with patch("hermes_cli.skills_config.load_config", return_value=cfg),          patch("hermes_cli.skills_config.save_config") as mock_save:
        cmd_preloaded(args)
    assert cfg["skills"]["preloaded"] == ["prompt-injection-defense"]
    mock_save.assert_called_once()
    captured = capsys.readouterr()
    assert "Added" in captured.out


def test_cmd_preloaded_add_duplicate(capsys):
    cfg = _make_config(["prompt-injection-defense"])
    args = MagicMock(preloaded_action="add", skill="prompt-injection-defense")
    with patch("hermes_cli.skills_config.load_config", return_value=cfg),          patch("hermes_cli.skills_config.save_config") as mock_save:
        cmd_preloaded(args)
    mock_save.assert_not_called()
    captured = capsys.readouterr()
    assert "already" in captured.out


def test_cmd_preloaded_remove(capsys):
    cfg = _make_config(["prompt-injection-defense"])
    args = MagicMock(preloaded_action="remove", skill="prompt-injection-defense")
    with patch("hermes_cli.skills_config.load_config", return_value=cfg),          patch("hermes_cli.skills_config.save_config") as mock_save:
        cmd_preloaded(args)
    assert cfg["skills"]["preloaded"] == []
    mock_save.assert_called_once()
    captured = capsys.readouterr()
    assert "Removed" in captured.out


def test_cmd_preloaded_no_action(capsys):
    cfg = _make_config(["prompt-injection-defense"])
    args = MagicMock(preloaded_action=None)
    with patch("hermes_cli.skills_config.load_config", return_value=cfg):
        cmd_preloaded(args)
    captured = capsys.readouterr()
    assert "prompt-injection-defense" in captured.out
    assert "Usage:" in captured.out