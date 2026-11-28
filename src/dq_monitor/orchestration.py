"""Точка входа для внешнего планировщика: что делает одна задача и чем она заканчивается.

DAG Airflow только вызывает run_task и переводит итог в статус задачи. Выбор режима,
разбор логического времени и правило «нарушения означают неуспех задачи» живут здесь,
поэтому замена Airflow на cron или другой планировщик не меняет поведение системы.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import Engine

from dq_monitor.coordination import RunInProgressError
from dq_monitor.report import format_run
from dq_monitor.runner import RunReport, as_aware_utc, run_checks
from dq_monitor.scheduling import run_due_checks


@dataclass(frozen=True)
class TaskResult:
    # success: проверки выполнены и прошли; failed: есть fail или error;
    # skipped: выполнять нечего или уже идёт другой прогон
    state: Literal["success", "failed", "skipped"]
    message: str
    report: RunReport | None = None

    @property
    def log(self) -> str:
        return format_run(self.report) if self.report else self.message


def run_task(meta_engine: Engine, run_type: str, logical_now: str | None = None) -> TaskResult:
    """Выполняет одну задачу планировщика.

    run_type "scheduled" означает запуск по расписанию: выполняются проверки, у которых
    по cron наступило время (по реальным часам), logical_now не используется.
    Иначе это ручной запуск: выполняются все активные проверки на logical_now
    (ISO 8601, время без пояса считается UTC) или на текущее время.
    """
    try:
        if run_type == "scheduled":
            report = run_due_checks(meta_engine)
        else:
            moment = as_aware_utc(datetime.fromisoformat(logical_now)) if logical_now else None
            report = run_checks(meta_engine, moment or datetime.now(UTC))
    except RunInProgressError as exc:
        return TaskResult("skipped", str(exc))

    if report is None:
        return TaskResult("skipped", "Нет наступивших проверок")
    if not report.ok:
        return TaskResult("failed", f"Прогон {report.run_id}: найдены нарушения или ошибки", report)
    return TaskResult("success", f"Прогон {report.run_id}: нарушений нет", report)
