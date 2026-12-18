"""Веб-интерфейс: настройка проверок и просмотр результатов.

Интерфейс только вызывает ядро (run_checks) и читает базу метаданных.
Логики проверок здесь нет. Рассчитан на локальный однопользовательский стенд,
поэтому авторизации нет.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from starlette.concurrency import run_in_threadpool

from dq_monitor.checks import create_check, validate_scope
from dq_monitor.config import Settings, get_settings
from dq_monitor.connectors import connector_for
from dq_monitor.coordination import RunInProgressError
from dq_monitor.errors import error_text
from dq_monitor.meta.models import (
    CheckResult,
    Connection,
    Dataset,
    DqCheck,
    Incident,
    Notification,
    Run,
)
from dq_monitor.report import format_value
from dq_monitor.runner import as_aware_utc, run_checks
from dq_monitor.web.charts import metric_chart
from dq_monitor.web.forms import (
    CHECK_LABELS,
    DatasetFields,
    SourceFields,
    check_form,
    parameter_fields,
)

HERE = Path(__file__).resolve().parent
PAGE_SIZE = 30
STATUSES = ("pass", "fail", "error", "skip", "pending")

templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["number"] = format_value
templates.env.filters["utc"] = lambda d: d.strftime("%d.%m.%Y %H:%M") if d else "—"

router = APIRouter()


def get_session(request: Request) -> Iterator[Session]:
    """Сессия базы метаданных на время одного запроса."""
    with Session(request.app.state.engine) as session:
        yield session


DbSession = Annotated[Session, Depends(get_session)]
PageNumber = Annotated[int, Query(ge=1)]


def render(request: Request, name: str, status_code: int = 200, **context):
    context.setdefault("notice", request.query_params.get("notice"))
    context["labels"] = CHECK_LABELS
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def redirect(url: str, notice: str | None = None) -> RedirectResponse:
    """После POST перенаправляем на страницу, сообщение передаём в адресе."""
    if notice:
        url += ("&" if "?" in url else "?") + "notice=" + quote(notice[:500])
    return RedirectResponse(url, status_code=303)


def get_or_404(session: Session, model, key):
    item = session.get(model, key)
    if item is None:
        raise HTTPException(404, "Запись не найдена")
    return item


def latest_results(session: Session) -> dict[int, CheckResult]:
    """Последний результат каждой проверки."""
    last_ids = select(func.max(CheckResult.id)).group_by(CheckResult.check_id)
    rows = session.scalars(
        select(CheckResult).where(CheckResult.id.in_(last_ids)).options(joinedload(CheckResult.run))
    )
    return {row.check_id: row for row in rows}


def last_status(results: dict[int, CheckResult], check: DqCheck) -> str:
    return results[check.id].status if check.id in results else "pending"


def default_run_time(session: Session) -> datetime:
    """Время оценки по умолчанию: как у последнего прогона, иначе текущее."""
    last = session.scalar(select(Run.logical_now).order_by(Run.id.desc()).limit(1))
    return last or datetime.now(UTC)


# ---------- Обзор ----------


@router.get("/")
def dashboard(request: Request, session: DbSession):
    checks = session.scalars(select(DqCheck)).all()
    results = latest_results(session)
    counts = dict.fromkeys(STATUSES, 0)
    for check in checks:
        if check.is_active:
            counts[last_status(results, check)] += 1
    incidents = session.scalars(
        select(Incident)
        .where(Incident.state == "open")
        .options(joinedload(Incident.check))
        .order_by(Incident.id.desc())
    ).all()
    runs = session.scalars(select(Run).order_by(Run.id.desc()).limit(8)).all()
    return render(
        request,
        "dashboard.html",
        counts=counts,
        active=sum(check.is_active for check in checks),
        total=len(checks),
        incidents=incidents,
        runs=runs,
        run_time=default_run_time(session),
    )


# ---------- Проверки ----------


@router.get("/checks")
def checks_list(
    request: Request,
    session: DbSession,
    status: str = "all",
    dataset: str = "",
):
    if status != "all" and status not in STATUSES:
        raise HTTPException(400, "Неверный фильтр статуса")
    if dataset and not dataset.isdigit():
        raise HTTPException(400, "Неверная таблица")
    dataset_id = int(dataset) if dataset else None

    checks = session.scalars(
        select(DqCheck).options(joinedload(DqCheck.dataset)).order_by(DqCheck.id)
    ).all()
    results = latest_results(session)
    if dataset_id is not None:
        checks = [c for c in checks if c.dataset_id == dataset_id]
    if status != "all":
        checks = [c for c in checks if last_status(results, c) == status]

    return render(
        request,
        "checks.html",
        checks=checks,
        results=results,
        datasets=session.scalars(select(Dataset).order_by(Dataset.table_name)).all(),
        status=status,
        dataset_id=dataset_id,
    )


def check_editor(request, session, check=None, form=None, error=None):
    """Форма создания или изменения проверки."""
    form = form or {}
    selected = form.get("check_type") or (check.check_type if check else "row_count")
    if selected not in CHECK_LABELS:
        selected = "row_count"
    datasets = session.scalars(
        select(Dataset)
        .options(joinedload(Dataset.connection))
        .order_by(Dataset.schema_name, Dataset.table_name)
    ).all()
    return render(
        request,
        "check_form.html",
        status_code=422 if error else 200,
        check=check,
        form=form,
        selected=selected,
        datasets=datasets,
        error=error,
        groups=parameter_fields(selected, check.params if check else {}, form or None),
    )


@router.get("/checks/new")
def new_check(request: Request, session: DbSession):
    return check_editor(request, session)


@router.post("/checks/new")
async def add_check(request: Request, session: DbSession):
    return save_check(request, session, await request.form())


@router.get("/checks/{check_id}")
def check_detail(request: Request, check_id: int, session: DbSession):
    check = get_or_404(session, DqCheck, check_id)
    rows = session.scalars(
        select(CheckResult)
        .where(CheckResult.check_id == check_id)
        .options(joinedload(CheckResult.run))
        .order_by(CheckResult.id.desc())
        .limit(100)
    ).all()
    # Для графика точки идут по логическому времени
    chart_rows = sorted(rows, key=lambda r: (r.run.logical_now, r.id))
    incidents = session.scalars(
        select(Incident).where(Incident.check_id == check_id).order_by(Incident.id.desc()).limit(20)
    ).all()
    return render(
        request,
        "check_detail.html",
        check=check,
        rows=rows,
        chart=metric_chart(chart_rows),
        incidents=incidents,
        run_time=default_run_time(session),
    )


@router.get("/checks/{check_id}/edit")
def edit_check(request: Request, check_id: int, session: DbSession):
    return check_editor(request, session, get_or_404(session, DqCheck, check_id))


@router.post("/checks/{check_id}/edit")
async def update_check(request: Request, check_id: int, session: DbSession):
    check = get_or_404(session, DqCheck, check_id)
    return save_check(request, session, await request.form(), check)


def save_check(request, session, form, check=None):
    """Параметры проверяет та же модель, что и ядро (см. forms.check_form)."""
    try:
        values = check_form(form)
        dataset = get_or_404(session, Dataset, values["dataset_id"])
        validate_scope(create_check(values["check_type"], values["params"]), dataset.batch_column)
        if check is None:
            check = DqCheck(**values)
            session.add(check)
        else:
            for key, value in values.items():
                setattr(check, key, value)
        session.commit()
    except IntegrityError:
        session.rollback()
        error = "Проверка с таким именем для этой таблицы уже существует"
        return check_editor(request, session, check if check and check.id else None, form, error)
    except ValueError as exc:
        session.rollback()
        return check_editor(request, session, check, form, error_text(exc))
    return redirect(f"/checks/{check.id}", "Проверка сохранена")


@router.post("/checks/{check_id}/toggle")
def toggle_check(check_id: int, session: DbSession):
    check = get_or_404(session, DqCheck, check_id)
    check.is_active = not check.is_active
    session.commit()
    notice = "Проверка включена" if check.is_active else "Проверка выключена"
    return redirect(f"/checks/{check_id}", notice)


# ---------- Прогоны ----------


@router.post("/runs")
async def launch_run(request: Request):
    form = await request.form()
    engine = request.app.state.engine
    try:
        logical_now = (
            as_aware_utc(datetime.fromisoformat(form["logical_now"]))
            if form.get("logical_now")
            else datetime.now(UTC)
        )
        check_ids = [int(form["check_id"])] if form.get("check_id") else None
        if check_ids:
            with Session(engine) as session:
                if not get_or_404(session, DqCheck, check_ids[0]).is_active:
                    raise ValueError("Проверка выключена: включите её, чтобы запустить")
        # Прогон блокирующий, поэтому выполняется в отдельном потоке
        report = await run_in_threadpool(run_checks, engine, logical_now, check_ids=check_ids)
    except (ValueError, OverflowError, RunInProgressError) as exc:
        # OverflowError: время вне допустимого диапазона, например 0001-01-01
        return redirect("/runs", str(exc))
    return redirect(f"/runs/{report.run_id}", "Прогон завершён")


@router.get("/runs")
def runs_list(
    request: Request,
    session: DbSession,
    page_number: PageNumber = 1,
):
    offset = (page_number - 1) * PAGE_SIZE
    runs = session.scalars(
        select(Run).order_by(Run.id.desc()).offset(offset).limit(PAGE_SIZE + 1)
    ).all()
    return render(
        request,
        "runs.html",
        runs=runs[:PAGE_SIZE],
        more=len(runs) > PAGE_SIZE,
        page_number=page_number,
    )


@router.get("/runs/{run_id}")
def run_detail(request: Request, run_id: int, session: DbSession):
    run = get_or_404(session, Run, run_id)
    rows = session.scalars(
        select(CheckResult)
        .where(CheckResult.run_id == run_id)
        .options(joinedload(CheckResult.check))
        .order_by(CheckResult.check_id)
    ).all()
    return render(request, "run_detail.html", run=run, rows=rows)


# ---------- Инциденты и уведомления ----------


@router.get("/incidents")
def incidents_list(
    request: Request,
    session: DbSession,
    state: str = "open",
    page_number: PageNumber = 1,
):
    if state not in ("all", "open", "closed"):
        raise HTTPException(400, "Неверное состояние инцидента")
    query = select(Incident).options(joinedload(Incident.check)).order_by(Incident.id.desc())
    if state != "all":
        query = query.where(Incident.state == state)
    rows = session.scalars(query.offset((page_number - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)).all()
    return render(
        request,
        "incidents.html",
        incidents=rows[:PAGE_SIZE],
        more=len(rows) > PAGE_SIZE,
        state=state,
        page_number=page_number,
    )


@router.get("/notifications")
def notifications_list(
    request: Request,
    session: DbSession,
    status: str = "all",
    page_number: PageNumber = 1,
):
    if status not in ("all", "pending", "sent", "failed"):
        raise HTTPException(400, "Неизвестный статус доставки")
    query = (
        select(Notification)
        .options(joinedload(Notification.incident).joinedload(Incident.check))
        .order_by(Notification.id.desc())
    )
    if status != "all":
        query = query.where(Notification.status == status)
    rows = session.scalars(query.offset((page_number - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)).all()
    return render(
        request,
        "notifications.html",
        notifications=rows[:PAGE_SIZE],
        more=len(rows) > PAGE_SIZE,
        status=status,
        page_number=page_number,
    )


# ---------- Источники ----------


@router.get("/sources")
def sources_list(request: Request, session: DbSession):
    sources = session.scalars(select(Connection).order_by(Connection.id)).all()
    datasets = session.scalars(
        select(Dataset).options(joinedload(Dataset.connection)).order_by(Dataset.id)
    ).all()
    return render(request, "sources.html", sources=sources, datasets=datasets)


@router.post("/sources")
async def add_source(request: Request, session: DbSession):
    form = await request.form()
    try:
        values = SourceFields.model_validate({k: form.get(k) for k in SourceFields.model_fields})
        session.add(Connection(db_type="postgres", **values.model_dump()))
        session.commit()
    except IntegrityError:
        return redirect("/sources", "Имя подключения уже занято")
    except ValueError as exc:
        return redirect("/sources", error_text(exc))
    return redirect("/sources", "Подключение добавлено")


@router.post("/datasets")
async def add_dataset(request: Request, session: DbSession):
    form = await request.form()
    try:
        values = DatasetFields.model_validate(
            {k: form.get(k) or None for k in DatasetFields.model_fields}
        )
        get_or_404(session, Connection, values.connection_id)
        session.add(Dataset(**values.model_dump()))
        session.commit()
    except IntegrityError:
        return redirect("/sources", "Эта таблица уже зарегистрирована")
    except ValueError as exc:
        return redirect("/sources", error_text(exc))
    return redirect("/sources", "Таблица зарегистрирована")


@router.post("/sources/{source_id}/test")
async def test_source(source_id: int, session: DbSession):
    source = get_or_404(session, Connection, source_id)

    def probe():
        with connector_for(source, 3) as connector:
            connector.fetch_one("SELECT 1", {})

    try:
        await run_in_threadpool(probe)
    except Exception as exc:
        return redirect("/sources", error_text(exc))
    return redirect("/sources", "Подключение работает")


@router.get("/health")
def health(session: DbSession):
    session.execute(select(1))
    return {"status": "ok"}


def create_app(engine: Engine | None = None, settings: Settings | None = None) -> FastAPI:
    """Создаёт приложение. В тестах передаётся своя база, иначе берётся meta из настроек."""
    if engine is None:
        settings = settings or get_settings()
        engine = create_engine(settings.meta_url, connect_args={"connect_timeout": 5})
    app = FastAPI(title="dq-monitor", docs_url=None, redoc_url=None)
    app.state.engine = engine
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(router)
    return app
