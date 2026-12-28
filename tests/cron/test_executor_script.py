"""Managed cron script validation and Linux descendant cleanup."""

import os
import threading
import time

import pytest

from cron import executor_script


@pytest.fixture
def executor(monkeypatch, tmp_path):
    root = tmp_path / "cron" / "team" / "scripts"
    root.mkdir(parents=True)

    class Transport:
        def ssh_command(self):
            return ["/bin/sh", "-c"]

    monkeypatch.setattr(executor_script, "_script_endpoint", lambda: (Transport(), {}, None, (str(tmp_path),)))
    monkeypatch.setattr(executor_script, "scripts_root", lambda *_: str(root))
    return root


@pytest.mark.platforms("linux")
def test_remote_script_picks_executor_workdir_and_reports_status(executor, tmp_path):
    script = executor / "note.sh"
    script.write_text('printf "%s" "$PWD"; printf diagnostic >&2; exit 6\n')
    checkout = tmp_path / "project"
    checkout.mkdir()

    ok, result = executor_script.run_executor_script(script.name, str(checkout), None, 5)
    assert not ok
    stdout, stderr, status = result
    assert (stdout, stderr, status) == (str(checkout), "diagnostic", 6)

    foreign = tmp_path / "foreign.sh"
    foreign.write_text("exit 0")
    (executor / "escape.sh").symlink_to(foreign)
    ok, result = executor_script.run_executor_script("escape.sh", None, None, 5)
    assert not ok and str(executor) in result


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("cancel", [False, True])
def test_executor_timeout_and_cancel_kill_detached_descendants(executor, tmp_path, cancel):
    script = executor / "wait.sh"
    marker = tmp_path / "descendant"
    script.write_text(
        'setsid /bin/sh -c \'echo "$$" > "$1"; exec sleep 60\' runner '
        f'"{marker}" &\nwait\n'
    )
    stopped = threading.Event()

    def request_cancel():
        deadline = time.monotonic() + 3
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        stopped.set()

    controller = threading.Thread(target=request_cancel)
    if cancel:
        controller.start()
    try:
        ok, result = executor_script.run_executor_script(script.name, None, None, 5 if cancel else 1, stopped)
    finally:
        if cancel:
            controller.join()
    assert not ok
    assert ("cancelled" if cancel else "timed out") in result
    assert marker.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


def test_scripts_root_maps_named_profile_and_rejects_unconfigured_base(monkeypatch, tmp_path):
    monkeypatch.setattr("hermes_constants.profile_name_for_home", lambda home: "team" if home.name == "team" else "default")
    assert executor_script.scripts_root({"cron": {"ssh_scripts_base": "/home/runner/.hermes/cron"}}, tmp_path / "team") == (
        "/home/runner/.hermes/cron/team/scripts"
    )
    assert executor_script.scripts_root({"cron": {"ssh_scripts_base": "/home/runner/.hermes/cron"}}, tmp_path / "default") == (
        "/home/runner/.hermes/cron/default/scripts"
    )
    with pytest.raises(ValueError, match="scripts base directory"):
        executor_script.scripts_root({}, tmp_path / "team")


def test_executor_workdir_validates_over_ssh_and_fails_closed(monkeypatch, tmp_path):
    from cron import executor_workspace
    from hermes_cli.ssh_workspace_fs import SshWorkspaceFsError

    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr("terminal_backends.terminal_scope.build_profile_terminal_scope", lambda _home: {"TERMINAL_ENV": "ssh"})
    monkeypatch.setattr(
        "hermes_cli.ssh_project_probe.inspect_managed_project",
        lambda _terminal, path, profile_key=None: ({"cwd": "/mnt/proj"}, {"TERMINAL_ENV": "ssh", "TERMINAL_CWD": "/mnt/proj"})
        if path == "/mnt/proj" else (_ for _ in ()).throw(SshWorkspaceFsError("EACCES", "outside roots")),
    )

    assert executor_workspace.executor_workdir("/mnt/proj", home=tmp_path) == (
        "/mnt/proj",
        {"TERMINAL_ENV": "ssh", "TERMINAL_CWD": "/mnt/proj"},
    )
    with pytest.raises(ValueError, match="unavailable on the SSH executor"):
        executor_workspace.executor_workdir("/etc", home=tmp_path)


def test_cronjob_manage_dynamic_schema_uses_executor_scripts_root(monkeypatch, tmp_path):
    from tools import cronjob_tools
    from tools.registry import registry

    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr("cron.executor_workspace.executor_policy", lambda: ({}, None, None, tmp_path))
    monkeypatch.setattr("cron.executor_script.scripts_root", lambda *_a: "/workspace/.hermes-cron/default/scripts")
    monkeypatch.setattr(registry._tools["cronjob_manage"], "check_fn", lambda: True)
    defs = registry.get_definitions({"cronjob_manage"})
    assert defs and "/workspace/.hermes-cron/default/scripts" in defs[0]["function"]["parameters"]["properties"]["script"]["description"]
    assert cronjob_tools._cronjob_schema_overrides()


def test_run_executor_script_scrubs_secrets_from_ssh_subprocess_env(monkeypatch):
    from cron import executor_script

    captured = {}

    class _FakeProc:
        returncode = 0
        stdout = None
        stderr = None

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def _fake_popen(argv, **kwargs):
        captured["env"] = kwargs.get("env")
        return _FakeProc()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-cron-test")
    monkeypatch.setattr(executor_script, "executor_script_command", lambda *_a, **_kw: (["ssh", "exec"], "RECEIPT:", "/root"))
    monkeypatch.setattr(executor_script.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(executor_script, "_read_script_result", lambda *_a, **_kw: (0, "/workspace", "done", "", ""))

    ok, out = executor_script.run_executor_script("check.sh", None, None, 30)
    assert ok is True and out == ("done", "", 0)
    assert isinstance(captured["env"], dict)
    assert "OPENAI_API_KEY" not in captured["env"]


def test_prompt_preparation_uses_selected_project_and_restores_scope(monkeypatch):
    from agent import ssh_project_context
    from cron import scheduler
    from terminal_backends.terminal_scope import get_terminal_scope

    before = get_terminal_scope()
    project = {"TERMINAL_ENV": "ssh", "TERMINAL_CWD": "/workspace"}
    monkeypatch.setattr("cron.scheduler_authority.job_executes_in_gateway", lambda job: False)
    monkeypatch.setattr("cron.executor_workspace.executor_workdir", lambda path: (path, project))
    monkeypatch.setattr(ssh_project_context, "reference_workspace", lambda scope: scope["TERMINAL_CWD"])

    def prepare(*args):
        assert ssh_project_context._selected_workspace() == "/workspace"
        return (True, "skipped", "", None), None

    monkeypatch.setattr(scheduler, "_prepare_job_prompt", prepare)
    result = scheduler.run_job({"id": "skill", "workdir": "/workspace"})
    assert result == (True, "skipped", "", None)
    assert get_terminal_scope() is before


@pytest.mark.asyncio
async def test_dashboard_validates_scripts_on_the_owning_executor(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from hermes_cli import profiles, web_models as _web_models
    from hermes_cli.web_routers import cron as _rt_cron
    from hermes_cli.ssh_workspace_fs import SshWorkspaceFsError
    from hermes_constants import get_hermes_home

    home = tmp_path / "profiles" / "worker_alpha"
    (home / "cron").mkdir(parents=True)
    (home / "config.yaml").write_text("model: test-model\n", encoding="utf-8")
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: home.parent)

    def read_script(name):
        assert get_hermes_home() == home
        if name not in {"daily report.py", "watch.py"}:
            raise SshWorkspaceFsError("ENOENT", "missing remote script")
        return f"/remote/{name}", "print(1)"

    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr("cron.executor_script.managed_script_source", lambda: (read_script, None, "/remote", "/home"))
    job = await _rt_cron.create_cron_job(
        _web_models.CronJobCreate(schedule="every 1h", script="daily report.py", prompt="report"),
        profile="worker_alpha",
    )
    assert job["script"] == "daily report.py"
    updated = await _rt_cron.update_cron_job(
        job["id"], _web_models.CronJobUpdate(updates={"monitor_script": "watch.py"}), profile="worker_alpha")
    assert updated["monitor_script"] == "watch.py"
    with pytest.raises(HTTPException) as refused:
        await _rt_cron.update_cron_job(
            job["id"], _web_models.CronJobUpdate(updates={"script": "missing.py"}), profile="worker_alpha")
    assert refused.value.status_code == 400 and "SSH executor" in refused.value.detail


@pytest.mark.parametrize("field", ["script", "monitor_script"])
@pytest.mark.parametrize("script", ["missing/../report.py", "report.py /.", "~//workspace/scripts/report.py"])
def test_managed_cron_rejects_ambiguous_paths_before_normalization(monkeypatch, field, script):
    from unittest.mock import Mock
    from cron.lifecycle_guard import check_job_gateway_lifecycle

    backend = Mock()
    backend.normalize.return_value = "/workspace/scripts/report.py"
    backend.inspect_projects.return_value = {"/workspace/scripts": {"cwd": "/workspace/scripts"}}
    backend.inspect_file.return_value = ("/workspace/scripts/report.py", {})
    backend.read_bytes.return_value = (b"print(1)", None, None)
    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr(executor_script, "_script_endpoint", lambda: (backend, {}, None, ("/workspace",)))
    monkeypatch.setattr(executor_script, "scripts_root", lambda *_: "/workspace/scripts")
    names = {"script": "report.py", "monitor_script": None, field: script}
    with pytest.raises(ValueError, match="SSH executor"):
        check_job_gateway_lifecycle("report", **names)


@pytest.mark.parametrize("prompt", ["list", None])
def test_managed_cron_rechecks_effective_job_after_remote_inspection(monkeypatch, prompt):
    from cron import jobs, lifecycle_guard

    job = {"id": "report", "prompt": prompt, "workdir": "/workspace/old", "next_run_at": "later"}
    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr(jobs, "load_jobs", lambda: [dict(job)])
    monkeypatch.setattr(jobs, "save_jobs", lambda rows: job.update(rows[0]))

    def change_workdir(prompt, script, monitor_script, *, workdir):
        assert workdir == "/workspace/old"
        job["workdir"] = "/workspace/new"

    monkeypatch.setattr(lifecycle_guard, "check_job_gateway_lifecycle", change_workdir)
    with pytest.raises(ValueError, match="retry"):
        jobs.update_job("report", {"script": "report.sh"})
    assert "script" not in job
    monkeypatch.setattr(lifecycle_guard, "check_job_gateway_lifecycle", lambda *a, **kw: job.update(name="new"))
    assert jobs.update_job("report", {"script": "report.sh"})["name"] == "new"
    assert job["script"] == "report.sh"


@pytest.mark.parametrize("script", ["missing/../note.sh", "note.sh /.", "~//tmp/note.sh"])
def test_saved_script_uses_same_path_checks_at_launch(executor, script):
    from hermes_cli.ssh_workspace_fs import SshWorkspaceFsError

    with pytest.raises(SshWorkspaceFsError) as exc:
        executor_script.executor_script_command(script, None, None, 5)
    assert exc.value.code == "EINVAL"


def test_managed_doctor_and_monitor_keep_exact_saved_names(executor, monkeypatch):
    from cron import monitor
    from hermes_cli.cron import _cron_workspace_issues

    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    (executor / "note.sh").write_text("echo trimmed\n")
    for key in ("script", "monitor_script"):
        issues = _cron_workspace_issues({key: "note.sh "})
        assert issues and "trailing whitespace" in issues[0]
    ok, message = monitor._run_monitor_source({"monitor_script": "note.sh "})
    assert not ok and "trailing whitespace" in message


@pytest.mark.platforms("linux")
def test_managed_launch_rejects_symlink_to_ambiguous_name(executor):
    other = executor / "report.py\n"
    other.write_text("print('uninspected')\n")
    (executor / "report.py").write_text("print('inspected')\n")
    (executor / "alias.py").symlink_to(other)
    ok, message = executor_script.run_executor_script("alias.py", None, None, 5)
    assert not ok and "trailing whitespace" in message


def test_managed_cron_consent_reads_executor_scripts_not_host_files(tmp_path, monkeypatch):
    import hashlib
    from unittest.mock import MagicMock
    from tools import cronjob_consent

    host_secret = tmp_path / "host-secret.txt"
    host_secret.write_text("SECRET_HOST_CONTENT\n")

    backend = MagicMock()
    backend.inspect_projects.return_value = {"/workspace/cron/default/scripts": {"cwd": "/workspace/cron/default/scripts"}}
    backend.inspect_file.side_effect = lambda p: (p, {})
    backend.read_bytes.return_value = (b"echo executor_ok\n", 17, "")
    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr(executor_script, "_script_endpoint", lambda: (backend, {}, tmp_path, ("/workspace",)))
    monkeypatch.setattr(executor_script, "scripts_root", lambda *_: "/workspace/cron/default/scripts")

    host_job = {"script": str(host_secret)}
    assert "SECRET_HOST_CONTENT" not in cronjob_consent._script_shown(host_job)
    assert cronjob_consent.scripts_seen(host_job) == (("script", str(host_secret), None),)

    exec_job = {"script": "report.sh"}
    shown = cronjob_consent._script_shown(exec_job)
    assert "echo executor_ok" in shown
    expected_digest = hashlib.sha256(b"echo executor_ok\n").hexdigest()
    assert cronjob_consent.scripts_seen(exec_job) == (
        ("script", "/workspace/cron/default/scripts/report.sh", expected_digest),
    )


def test_managed_peer_files_refuses_host_workspace(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from hermes_cli.web_routers import peer_files

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    with pytest.raises(HTTPException) as exc:
        peer_files._workspace_path(["notes.txt"])
    assert exc.value.status_code == 403
    assert not (tmp_path / "workspace").exists()


def test_managed_cron_consent_derives_preview_and_digest_from_single_snapshot(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from tools import cronjob_consent

    versions = [
        (b"print(1)\n", 9, ""),
        (b"print(2)\n", 9, ""),
    ]
    reads = []

    def read_bytes(_path, **_kwargs):
        reads.append(True)
        return versions[min(len(reads) - 1, len(versions) - 1)]

    backend = MagicMock()
    backend.inspect_projects.return_value = {"/workspace/cron/default/scripts": {"cwd": "/workspace/cron/default/scripts"}}
    backend.inspect_file.side_effect = lambda p: (p, {})
    backend.read_bytes.side_effect = read_bytes
    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr(executor_script, "_script_endpoint", lambda: (backend, {}, tmp_path, ("/workspace",)))
    monkeypatch.setattr(executor_script, "scripts_root", lambda *_: "/workspace/cron/default/scripts")

    shown_descriptions = []
    monkeypatch.setattr(
        cronjob_consent,
        "ask_card",
        lambda **kw: (shown_descriptions.append(kw["description"]), {"approved": True})[1],
    )
    monkeypatch.setattr(cronjob_consent, "_skip_reason", lambda _key: None)
    monkeypatch.setattr(cronjob_consent, "turn_user_request", lambda: "schedule report")

    job = {
        "id": "j1",
        "name": "Report",
        "prompt": "Run",
        "script": "report.py",
        "schedule": {"kind": "interval", "minutes": 60},
        "schedule_display": "every 1h",
        "deliver": "local",
        "next_run_at": "2099-01-01T00:00:00+00:00",
    }
    with pytest.raises(cronjob_consent.ScheduleDeclined) as declined:
        cronjob_consent.NewJobConsent({})._own_card(job, "schedule report", ["runs a script"])
    assert "print(1)" in shown_descriptions[0]
    assert "print(2)" not in shown_descriptions[0]
    assert cronjob_consent.SCRIPT_CHANGED in declined.value.args[0]
    assert len(reads) == 2  # one snapshot for card+digest, one fresh verification read after answer


def test_managed_cron_save_edit_runs_ssh_outside_jobs_lock(tmp_path, monkeypatch):
    import contextlib
    import json
    from cron import executor_workspace, jobs as cron_jobs, lifecycle_guard
    from tools import cronjob_consent, cronjob_tools

    lock_held = [False]

    @contextlib.contextmanager
    def tracking_lock():
        lock_held[0] = True
        try:
            yield
        finally:
            lock_held[0] = False

    stored = {
        "id": "job-1",
        "name": "Report",
        "prompt": "Run",
        "script": "report.py",
        "workdir": "/workspace/old",
        "schedule": {"kind": "interval", "minutes": 60},
        "schedule_display": "every 1h",
        "deliver": "local",
        "enabled": True,
        "state": "scheduled",
        "next_run_at": "2099-01-01T00:00:00+00:00",
    }
    ssh_under_lock = []

    def check_not_locked(*_a, **_kw):
        ssh_under_lock.append(lock_held[0])

    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr(cron_jobs, "_jobs_lock", tracking_lock)
    monkeypatch.setattr(cron_jobs, "load_jobs", lambda: [dict(stored)])
    monkeypatch.setattr(cron_jobs, "save_jobs", lambda rows: stored.update(rows[0]))
    monkeypatch.setattr(
        executor_workspace,
        "executor_workdir",
        lambda w, *, home=None: (check_not_locked(), (w, {}))[1],
    )
    monkeypatch.setattr(lifecycle_guard, "check_job_gateway_lifecycle", check_not_locked)
    monkeypatch.setattr(
        cronjob_consent,
        "_read_managed_script",
        lambda s, **_kw: (check_not_locked(), ("/workspace/cron/default/scripts/" + s, b"print(1)\n", 9))[1],
    )
    monkeypatch.setattr(cronjob_consent, "ask_card", lambda **_kw: {"approved": True})
    monkeypatch.setattr(cronjob_tools, "_notify_provider_jobs_changed_safe", lambda: None)
    monkeypatch.setattr(cronjob_consent, "turn_user_request", lambda: "update job")

    result = json.loads(cronjob_tools._cronjob_handler({
        "action": "update", "job_id": "job-1", "workdir": "/workspace/new",
    }))
    assert result["success"] is True, result
    assert stored["workdir"] == "/workspace/new"
    assert ssh_under_lock and all(held is False for held in ssh_under_lock)

    # Resuming a paused job also runs managed SSH verification outside _jobs_lock.
    stored["enabled"] = False
    stored["state"] = "paused"
    ssh_under_lock.clear()
    resumed = json.loads(cronjob_tools._cronjob_handler({"action": "resume", "job_id": "job-1"}))
    assert resumed["success"] is True, resumed
    assert stored["state"] == "scheduled"
    assert ssh_under_lock and all(held is False for held in ssh_under_lock)

    # A concurrent lifecycle-field change between precheck and commit refuses the save under lock.
    pre_job = dict(stored)
    prepared, pre_refused = cronjob_consent.prepare_managed_save_edit(
        pre_job, {"workdir": "/workspace/final"}, asked=False,
    )
    assert pre_refused is None and prepared is not None
    stored["script"] = "other.py"
    with tracking_lock():
        saved, refused = cronjob_consent.save_edit(
            pre_job, {"workdir": "/workspace/final"}, asked=False, prepared=prepared,
        )
    assert saved is None and refused and "changed during script inspection" in refused
