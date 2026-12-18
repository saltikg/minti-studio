from types import SimpleNamespace

from scripts import deploy_prod


def _result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_deploy_pauses_before_steps_and_resumes_after_verification(monkeypatch, capsys):
    calls = []

    def fake_run(command, *, capture=False):
        calls.append((list(command), capture))
        if capture:
            return _result(stdout="SAFE — no active jobs\n")
        return _result()

    monkeypatch.setattr(deploy_prod, "_run", fake_run)
    monkeypatch.setattr(deploy_prod, "_load_env_file", lambda: None)
    monkeypatch.setattr(
        deploy_prod,
        "set_outreach_sends_paused",
        lambda paused, **_kwargs: calls.append(("pause", paused)),
    )

    assert deploy_prod.main(["--services", "web", "worker"]) == 0
    assert ("pause", True) in calls
    assert ("pause", False) in calls
    assert calls.index(("pause", True)) < next(
        index for index, call in enumerate(calls) if isinstance(call[0], list) and "restart" in call[0]
    )
    output = capsys.readouterr().out
    assert "SENDS PAUSED" in output
    assert "SENDS RESUMED" in output
    assert "DEPLOY VERIFIED" in output


def test_failed_deploy_keeps_sends_paused(monkeypatch, capsys):
    pauses = []
    call_count = 0

    def fake_run(_command, *, capture=False):
        nonlocal call_count
        call_count += 1
        if capture:
            return _result(stdout="SAFE — no active jobs\n")
        return _result(returncode=1)

    monkeypatch.setattr(deploy_prod, "_run", fake_run)
    monkeypatch.setattr(deploy_prod, "_load_env_file", lambda: None)
    monkeypatch.setattr(deploy_prod, "set_outreach_sends_paused", lambda paused, **_kwargs: pauses.append(paused))

    assert deploy_prod.main(["--services", "web"]) == 1
    assert pauses == [True]
    assert "SENDS REMAIN PAUSED" in capsys.readouterr().out


def test_caution_requires_explicit_approval_before_pause(monkeypatch):
    pauses = []
    monkeypatch.setattr(
        deploy_prod,
        "_run",
        lambda _command, **_kwargs: _result(stdout="CAUTION — recent requests\n"),
    )
    monkeypatch.setattr(deploy_prod, "set_outreach_sends_paused", lambda paused, **_kwargs: pauses.append(paused))

    assert deploy_prod.main(["--services", "web"]) == 3
    assert pauses == []
