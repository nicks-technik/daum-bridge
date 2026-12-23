import subprocess

from daum_bridge import power


def test_shutdown_system_runs_scoped_sudo_command(monkeypatch):
    calls = {}

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(power.subprocess, "run", fake_run)

    result = power.shutdown_system()

    assert result == {
        "ok": True,
        "error": None,
        "command": "/usr/bin/sudo -n /sbin/shutdown -h now",
    }
    assert calls["command"] == [
        "/usr/bin/sudo",
        "-n",
        "/sbin/shutdown",
        "-h",
        "now",
    ]
    assert calls["kwargs"]["timeout"] == power.SHUTDOWN_TIMEOUT
    assert calls["kwargs"]["check"] is False


def test_shutdown_system_reports_missing_sudo(monkeypatch):
    def fake_run(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(power.subprocess, "run", fake_run)

    result = power.shutdown_system()

    assert result["ok"] is False
    assert "sudo was not found" in result["error"]


def test_shutdown_system_reports_password_refusal(monkeypatch):
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="sudo: a password is required",
        )

    monkeypatch.setattr(power.subprocess, "run", fake_run)

    result = power.shutdown_system()

    assert result["ok"] is False
    assert "sudo refused the shutdown without a password" in result["error"]


def test_shutdown_system_reports_timeout(monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="sudo", timeout=power.SHUTDOWN_TIMEOUT)

    monkeypatch.setattr(power.subprocess, "run", fake_run)

    result = power.shutdown_system()

    assert result["ok"] is False
    assert "did not return" in result["error"]


def test_shutdown_system_preserves_other_errors(monkeypatch):
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="Failed to power off: access denied",
        )

    monkeypatch.setattr(power.subprocess, "run", fake_run)

    result = power.shutdown_system()

    assert result["ok"] is False
    assert result["error"] == "Failed to power off: access denied"
