from pathlib import Path
from types import SimpleNamespace

from src import problem_report


def test_report_has_this_run_and_earlier_runs_without_the_user_name_or_secrets(monkeypatch, tmp_path):
    logs = tmp_path / "logs"
    (logs / "old" / "20261124-180000").mkdir(parents=True)
    home = Path.home()
    (logs / "worker.err.log").write_text(f"line\nTraceback in {home}\\clip.mp4\naccess_token=abc123 next\n")
    (logs / "old" / "20261124-180000" / "worker.err.log").write_text("earlier failure\n")
    config = SimpleNamespace(temp_dir=str(tmp_path / "data"), llm="claude-code:sonnet", whisper_model="turbo")
    monkeypatch.setattr(problem_report, "get_config", lambda: config)

    report = problem_report.build()

    assert "Traceback in ~" in report and str(home) not in report
    assert "abc123" not in report and "access_token=[hidden] next" in report
    assert "earlier failure" in report and "earlier run 20261124-180000" in report
    assert "claude-code:sonnet" in report
    assert len(report) <= problem_report.MAX_CHARS


def test_redact_hides_bearer_tokens_and_the_home_folder_in_any_case():
    home = str(Path.home())
    text = problem_report.redact(f'Authorization: Bearer abc123 {{"authorization": "Bearer xyz789"}} {home.upper()}\\x')
    assert "abc123" not in text and "xyz789" not in text, text
    assert home.upper() not in text and "~\\x" in text
