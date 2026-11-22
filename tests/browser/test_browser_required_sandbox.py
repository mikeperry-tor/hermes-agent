"""Required sandbox policy reaches agent and dock launches without weakening defaults."""
import os
import pytest

from browser import desktop_profile, launcher, session_cloud


@pytest.mark.parametrize("required", [False, True])
def test_dock_and_agent_agree_on_sandbox_policy(monkeypatch, required):
    monkeypatch.setattr(session_cloud, "browser_section", lambda: {"require_sandbox": required})
    monkeypatch.setattr(launcher, "needs_chromium_sandbox_bypass", lambda: True)
    monkeypatch.setattr(launcher, "_configured_chromium_args", list)
    agent = launcher.build_chromium_argv("chrome", "/profile", packaged=False, headed=True, sandbox_bypass=True)
    dock = desktop_profile.dock_argv("chrome", "/profile", sandbox_bypass=True)
    for argv in (agent, dock):
        assert ("--no-sandbox" in argv) is (not required)


def test_required_sandbox_overrides_userns_sandbox_probe(monkeypatch):
    monkeypatch.setattr(session_cloud, "browser_section", lambda: {"require_sandbox": True})
    monkeypatch.setattr(os, "geteuid", lambda: 10000)
    monkeypatch.setattr(launcher, "running_in_docker", lambda: False)
    monkeypatch.setattr(launcher, "apparmor_restricts_unprivileged_userns", lambda: False)
    monkeypatch.setattr(launcher, "userns_sandbox_blocked", lambda: True)
    monkeypatch.setattr(launcher, "_configured_chromium_args", list)
    assert launcher.needs_chromium_sandbox_bypass() is False
    agent = launcher.build_chromium_argv("chrome", "/profile", packaged=False, headed=True, sandbox_bypass=True)
    dock = desktop_profile.dock_argv("chrome", "/profile")
    for argv in (agent, dock):
        assert "--no-sandbox" not in argv
        assert "--disable-dev-shm-usage" not in argv


@pytest.mark.parametrize("origin", ["extra", "config"])
@pytest.mark.parametrize("flag", ["--no-sandbox", "-no-sandbox=1", "--single-process", "-disable-namespace-sandbox"])
def test_required_sandbox_rejects_conflicting_flags(monkeypatch, origin, flag):
    monkeypatch.setattr(session_cloud, "browser_section", lambda: {"require_sandbox": True})
    monkeypatch.setattr(launcher, "_configured_chromium_args", lambda: [flag] if origin == "config" else [])
    with pytest.raises(ValueError, match="conflicts"):
        launcher.build_chromium_argv("chrome", "/profile", packaged=False, headed=True,
                                     sandbox_bypass=True, extra_args=[flag] if origin == "extra" else [])


def test_require_sandbox_config_key_is_valid():
    from hermes_cli.config import _validate_config_key

    assert _validate_config_key("browser.require_sandbox") == (True, None)
