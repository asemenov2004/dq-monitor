"""Задача планировщика без Airflow: выбор режима, разбор времени, итог задачи."""

from datetime import UTC, datetime

import pytest

from dq_monitor import orchestration
from dq_monitor.coordination import RunInProgressError

ENGINE = object()


class FakeReport:
    def __init__(self, ok, run_id=7):
        self.ok, self.run_id = ok, run_id


@pytest.fixture
def calls(monkeypatch):
    calls = {}

    def due(engine):
        calls["due"] = engine
        return calls.get("result", FakeReport(True))

    def manual(engine, now):
        calls["manual"] = now
        return calls.get("result", FakeReport(True))

    monkeypatch.setattr(orchestration, "run_due_checks", due)
    monkeypatch.setattr(orchestration, "run_checks", manual)
    monkeypatch.setattr(orchestration, "format_run", lambda report: f"отчёт {report.run_id}")
    return calls


def test_scheduled_tick_runs_due_checks_and_ignores_logical_now(calls):
    result = orchestration.run_task(ENGINE, "scheduled", "2025-01-04T02:00")
    assert calls == {"due": ENGINE}
    assert result.state == "success"
    assert result.log == "отчёт 7"


def test_manual_run_uses_logical_now_as_utc(calls):
    orchestration.run_task(ENGINE, "manual", "2025-01-04T02:00")
    assert calls["manual"] == datetime(2025, 1, 4, 2, 0, tzinfo=UTC)


def test_manual_run_without_time_uses_now(calls):
    before = datetime.now(UTC)
    orchestration.run_task(ENGINE, "manual")
    assert calls["manual"] >= before


def test_violations_fail_the_task(calls):
    calls["result"] = FakeReport(False, run_id=12)
    result = orchestration.run_task(ENGINE, "manual")
    assert result.state == "failed"
    assert "Прогон 12" in result.message


def test_nothing_due_is_skipped(calls):
    calls["result"] = None
    result = orchestration.run_task(ENGINE, "scheduled")
    assert (result.state, result.report, result.log) == (
        "skipped",
        None,
        "Нет наступивших проверок",
    )


def test_concurrent_run_is_skipped(monkeypatch):
    def busy(engine):
        raise RunInProgressError("Уже выполняется другой прогон проверок")

    monkeypatch.setattr(orchestration, "run_due_checks", busy)
    result = orchestration.run_task(ENGINE, "scheduled")
    assert result.state == "skipped" and "другой прогон" in result.message


def test_bad_logical_now_is_an_error(calls):
    with pytest.raises(ValueError):
        orchestration.run_task(ENGINE, "manual", "не дата")
