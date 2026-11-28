"""Один DAG вызывает ядро. Данные и активные правила перечитываются при каждом запуске."""

from datetime import UTC, datetime, timedelta

from airflow.sdk import DAG, Param, task

with DAG(
    dag_id="dq_monitor_checks",
    description="Контроль качества данных: активные проверки по расписанию из meta",
    schedule="* * * * *",
    start_date=datetime(2026, 1, 1, tzinfo=UTC),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    tags=["dq-monitor"],
    params={
        "logical_now": Param(
            None,
            type=["null", "string"],
            description="Только для демонстрации: время из stand.clock, ISO 8601",
        )
    },
) as dag:

    @task(task_id="run_due_checks", retries=0, execution_timeout=timedelta(minutes=30))
    def execute_checks(params=None, dag_run=None):
        # Импорты и подключение к базе только во время задачи, не при разборе DAG.
        # Вся логика в ядре (dq_monitor.orchestration), здесь только перевод итога в статус.
        import logging

        from airflow.exceptions import AirflowException, AirflowSkipException

        from dq_monitor.db import meta_engine
        from dq_monitor.orchestration import run_task

        run_type = getattr(dag_run, "run_type", "manual")
        engine = meta_engine()
        try:
            result = run_task(
                engine, getattr(run_type, "value", run_type), (params or {}).get("logical_now")
            )
        finally:
            engine.dispose()
        logging.info("\n%s", result.log)
        if result.state == "skipped":
            raise AirflowSkipException(result.message)
        if result.state == "failed":
            raise AirflowException(result.message)

    execute_checks()
