# dq-monitor

Система автоматизированного контроля качества данных в хранилище данных.

Ядро выполняет проверки качества (полнота, уникальность, свежесть, объём, допустимые значения,
ссылочная целостность, произвольный SQL), хранит историю метрик и ищет в ней аномалии.
Правила настраиваются в веб-интерфейсе, проверки запускаются по расписанию из Airflow,
об инцидентах приходят уведомления на почту и в Mattermost.
Экспериментальное хранилище построено на PostgreSQL с тестовым набором TPC-H.

## Требования

- Python 3.12 или новее
- Docker с Docker Compose

## Быстрый старт

```bash
# 1. Настройки и окружение
cp .env.example .env
python -m venv .venv
source .venv/Scripts/activate   # Windows (Git Bash); в Linux/macOS: source .venv/bin/activate
pip install -e ".[web,dev,stand]"

# 2. Стенд: PostgreSQL, веб, почта Mailpit, Mattermost, отправка уведомлений (+ Airflow)
python scripts/mvp.py up --airflow

# 3. Полигон TPC-H и набор проверок (один раз; если полигон уже есть, init откажется)
python -m dq_stand init
python -m dq_stand load --days 30
python -m dq_stand register
python -m dq_monitor checks load checks/tpch.yaml
python -m dq_monitor checks load checks/tpch-anomalies.yaml
```

`mvp.py up` применяет миграции базы метаданных, создаёт в `.env` локальные пароли и
настраивает в Mattermost команду, канал и webhook. Повторный запуск безопасен: полигон
и история проверок сохраняются. `python scripts/mvp.py status` и `stop` показывают
состояние и останавливают контейнеры (данные остаются).

| Сервис | Адрес | Вход |
|---|---|---|
| Приложение | http://localhost:8000 | не нужен |
| Почта (Mailpit) | http://localhost:8025 | не нужен |
| Mattermost | http://localhost:8065 | `dqadmin`, пароль `MATTERMOST_ADMIN_PASSWORD` из `.env` |
| Airflow | http://localhost:8081 | `admin`, пароль `AIRFLOW_ADMIN_PASSWORD` из `.env` |

Демонстрация с инцидентом и уведомлениями: `python scripts/demo.py prepare`, затем
`run`, `break`, `run`, `repair`, `run`. Пошагово с ожидаемыми результатами:
[docs/mvp-demo.md](docs/mvp-demo.md). Модель данных базы метаданных: [docs/erd.md](docs/erd.md).

## Проверки качества

Семь типов проверок: `not_null` (доля пустых значений), `unique` (уникальность ключа), `freshness` (давность
последней загрузки), `row_count` (объём), `range` (границы и допустимые значения), `referential` (висячие ссылки),
`custom_sql` (произвольный запрос, возвращающий число нарушений). Для таблиц со столбцом партии проверяется
ожидаемая партия, то есть данные за сутки до логического времени прогона.

Набор проверок описывается в YAML-файле (пример: [checks/tpch.yaml](checks/tpch.yaml)):

```yaml
connection: tpch_warehouse
checks:
  - name: orders_custkey_not_null
    dataset: dwh.orders
    type: not_null
    params: {column: o_custkey, max_null_ratio: 0}
```

```bash
python -m dq_monitor checks load checks/tpch.yaml    # загрузить или обновить набор проверок
python -m dq_monitor checks list                     # список проверок и открытых инцидентов
python -m dq_monitor checks sql 8                    # показать SQL-запрос проверки
python -m dq_monitor run --now 2025-01-31T02:00      # прогон на заданное логическое время
```

Прогон сохраняет результаты в базе метаданных, открывает инцидент при первом нарушении и закрывает его
при первом успешном результате. Код выхода `run`: 0, если все проверки прошли, иначе 1.
Запросы проверок выполняются в режиме только чтения и с ограничением времени (`CHECK_STATEMENT_TIMEOUT_SEC`).

## Аномалии по истории метрик

Тип `anomaly` сравнивает число строк, долю NULL или среднее значение столбца с историей
предыдущих дней UTC. Используется двусторонняя z-оценка, по умолчанию окно 30 дней и порог 3.

```bash
alembic upgrade head
python -m dq_monitor checks load checks/tpch-anomalies.yaml
python -m dq_stand cycle --days 31
```

Набор добавляет 4 проверки к 22 правилам. Первые 30 дней накапливают историю со статусом
`SKIP`, с 31-го начинается оценка `PASS`/`FAIL`. Повторные прогоны одного дня не заменяют
разогрев. `SKIP` виден в отчёте, не меняет инцидент и сам по себе не делает код выхода ненулевым.

Параметры и ограничения: [docs/anomalies.md](docs/anomalies.md).
Сценарий этапа 3 через консоль и SQL-клиент: [docs/demo.md](docs/demo.md).

## Полигон TPC-H

Пакет `dq_stand` создаёт экспериментальное хранилище на данных TPC-H. Схема `src` хранит полный слепок данных,
в схему `dwh` заказы (`orders`) и их строки (`lineitem`) догружаются партиями «по дням». Каждый цикл загрузки
сдвигает модельные часы на сутки и загружает партию за предыдущий день.

```bash
python -m dq_stand init            # генерация TPC-H и создание схем (SF 1: около минуты)
python -m dq_stand load --days 30  # 30 циклов загрузки
python -m dq_stand status          # модельное время, число партий, отставание
python -m dq_stand reset           # очистить факты и вернуть часы в начало
python -m dq_stand register        # зарегистрировать таблицы dwh в базе метаданных
python -m dq_stand cycle --days 30 # 30 циклов «загрузить партию + прогнать проверки»
```

Полный путь с нуля до первого прогона:

```bash
python -m dq_stand init && alembic upgrade head && python -m dq_stand register
python -m dq_monitor checks load checks/tpch.yaml
python -m dq_stand cycle --days 30
```

Масштаб данных и начальная дата задаются в `.env` (`STAND_SCALE_FACTOR`, `STAND_START_DATE`).
Пороги объёма в `checks/tpch.yaml` подобраны для SF 1: на меньшем масштабе правила
`orders_row_count` и `lineitem_row_count` ожидаемо дают FAIL.

## Расписание: Airflow

Запускается в составе стенда (`mvp.py up --airflow`) или отдельно:
`docker compose -f compose.yaml -f compose.airflow.yaml up -d --build`.

UI: http://localhost:8081, пользователь `admin`, пароль из `AIRFLOW_ADMIN_PASSWORD`
(по умолчанию `airflow_local_password`). DAG `dq_monitor_checks` изначально на паузе.
Автоматический тик раз в минуту выполняет наступившие проверки из `meta` по cron в UTC.
Ручной Trigger выполняет все активные проверки и не сдвигает расписание. На модельных
данных для ручного запуска задаётся параметр `logical_now` из `dq_stand status`.

Тот же выбор расписаний доступен без Airflow: `python -m dq_monitor run --due`.
Шпаргалка запуска, демонстрация и устройство: [docs/airflow.md](docs/airflow.md).

## Веб-интерфейс

Запускается в составе стенда (`mvp.py up`) или отдельно:
`docker compose -f compose.yaml -f compose.web.yaml up -d --build`.

Открыть http://localhost:8000: формы восьми типов проверок, ручной запуск, графики,
история и инциденты. Для данных полигона в поле «Время оценки» указывается модельное
время (`python -m dq_stand status`). Подробности: [docs/web.md](docs/web.md).
Требования к MVP: [docs/mvp-requirements.md](docs/mvp-requirements.md).

## Уведомления

Почта и Mattermost; сообщения пишутся в очередь в базе метаданных, отправляет их
отдельный процесс с повторами. Mailpit принимает настоящие SMTP-письма, но никуда
их не пересылает: внешняя почта в демонстрации не используется. Журнал отправок
виден в приложении на странице «Уведомления».
Устройство очереди и настройка SMTP: [docs/notifications.md](docs/notifications.md).
Выбор мессенджера: [docs/messengers.md](docs/messengers.md).
Реализация MVP и измерения: [docs/mvp-implementation.md](docs/mvp-implementation.md).

## Разработка

Для работы только с ядром достаточно одного PostgreSQL, без остального стенда:

```bash
docker compose up -d             # PostgreSQL, базы warehouse и meta создаются автоматически
python -m dq_monitor ping        # проверить подключение к базам
alembic upgrade head             # создать таблицы базы метаданных
```

```bash
pytest          # тесты (интеграционные создают временные базы, нужен запущенный PostgreSQL)
pytest --cov=dq_monitor   # тесты с покрытием кода
ruff check .    # линтер
ruff format .   # форматирование
```

Принятые технические решения и их обоснование: [docs/decisions.md](docs/decisions.md).

## Лицензия

MIT, см. [LICENSE](LICENSE).
