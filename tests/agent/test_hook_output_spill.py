"""Tests for agent.hook_output_spill."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

import pytest

from agent import hook_output_spill as hos


class GetSpillConfigTests(unittest.TestCase):

    def test_load_config_exception_is_swallowed(self):
        with patch("hermes_cli.config.load_config", side_effect=RuntimeError("bad")):
            cfg = hos.get_spill_config()
        self.assertEqual(cfg["max_chars"], hos.DEFAULT_MAX_CHARS)
        self.assertTrue(cfg["enabled"])


class SpillIfOversizedTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="hermes-spill-test-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _cfg(self, **overrides):
        base = {
            "enabled": True,
            "max_chars": 100,
            "preview_head": 20,
            "preview_tail": 20,
            "directory": self.tmpdir,
        }
        base.update(overrides)
        return base

    def test_empty_and_none_are_noops(self):
        self.assertEqual(hos.spill_if_oversized("", config=self._cfg()), "")
        self.assertEqual(hos.spill_if_oversized(None, config=self._cfg()), "")

    def test_text_under_cap_is_unchanged(self):
        small = "x" * 50
        self.assertEqual(hos.spill_if_oversized(small, config=self._cfg()), small)

    def test_default_spill_file_is_found_by_the_archive_sweep(self):
        """The sweep keeps a file for as long as message text names it: it must read the name out of ours."""
        from session_rules.media import spillover_names_in_text
        from tools.results import get_spillover_dir
        text = "HEAD" + "x" * 200_000 + "TAIL"
        shown = hos.spill_injected(text, source="script output")
        (name,) = spillover_names_in_text(shown)
        path = get_spillover_dir() / name
        self.assertEqual(path.read_text(encoding="utf-8"), text + "\n")
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertIn(str(path), shown)
        self.assertTrue("HEAD" in shown and shown.endswith("TAIL") and len(shown) < 10_000)

    def test_hook_context_follows_the_models_window(self):
        from types import SimpleNamespace
        from agent.turn_context import _collect_pre_llm_call_context
        text = "x" * 60_000

        def context(window):
            agent = SimpleNamespace(session_id="s", model="m",
                                    context_compressor=SimpleNamespace(context_length=window))
            with patch("hermes_cli.lifecycle.invoke_hook", lambda *a, **kw: [{"context": text}]):
                return _collect_pre_llm_call_context(
                    agent, effective_task_id="t", turn_id="u", original_user_message="q", messages=[],
                    conversation_history=[])
        self.assertEqual(context(1_000_000), text)
        self.assertIn("plugin hook output truncated", context(32_000))


@pytest.mark.parametrize("directory", [None, "private", "cache/spillover"])
def test_ssh_preview_only_points_to_synced_outputs(tmp_path, monkeypatch, directory):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    config = {"enabled": True, "max_chars": 4, "preview_head": 3}
    if directory:
        config["directory"] = str(tmp_path / directory)
    preview = hos.spill_if_oversized("abcdefghi", session_id="s1", config=config)
    spill_dir = (tmp_path / directory / "s1") if directory else (tmp_path / "cache" / "spillover")
    saved, = spill_dir.glob("*.txt")
    assert saved.read_text() == "abcdefghi\n"
    assert "abc" in preview and str(tmp_path) not in preview
    if directory == "cache/spillover":
        assert f"~/.hermes/cache/spillover/s1/{saved.name}" in preview
    elif directory is None:
        assert f"~/.hermes/cache/spillover/{saved.name}" in preview
    else:
        assert "unavailable in this sandbox" in preview


if __name__ == "__main__":
    unittest.main()
