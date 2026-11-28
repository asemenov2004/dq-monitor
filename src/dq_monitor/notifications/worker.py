"""Отправка уведомлений из очереди (таблица notification).

Прогон проверок только записывает сообщения в таблицу, а отправляет их этот
отдельный процесс. Поэтому недоступность почты или мессенджера не мешает проверкам.

Как обрабатывается одно сообщение:
  1. увеличивается счётчик попыток, и это сразу сохраняется в базе;
  2. сообщение отправляется;
  3. при успехе статус sent, при ошибке failed и время следующей попытки
     (задержка растёт вдвое с каждой попыткой).
После max_attempts неудачных попыток сообщение остаётся failed и больше не отправляется.

Попытка записывается до отправки, поэтому если процесс упадёт посреди отправки,
сообщение будет отправлено повторно. Дубль возможен, потеря сообщения нет.

Закрытие инцидента отправляется только после открытия в том же канале,
чтобы сообщения в чате шли по порядку.
"""

import argparse
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, exists, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, aliased

from dq_monitor.db import meta_engine
from dq_monitor.meta.models import Notification
from dq_monitor.notifications.settings import NotificationSettings
from dq_monitor.notifications.transports import deliver, sanitized_error

NOTIFICATION_LOCK_KEY = 74261108


class WorkerInProgressError(RuntimeError):
    """В этой базе уже работает другой worker уведомлений."""


@contextmanager
def worker_lock(engine: Engine):
    """Не даёт запустить два процесса отправки одновременно (блокировка в PostgreSQL)."""
    with engine.connect() as conn:
        acquired = conn.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": NOTIFICATION_LOCK_KEY}
        )
        conn.commit()
        if not acquired:
            raise WorkerInProgressError("Уже работает worker уведомлений")
        try:
            yield conn
        finally:
            if not conn.invalidated:
                try:
                    conn.rollback()
                    conn.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": NOTIFICATION_LOCK_KEY}
                    )
                    conn.commit()
                except DBAPIError:
                    conn.invalidate()


def retry_delay(attempt: int, settings: NotificationSettings) -> float:
    """Задержка перед следующей попыткой: растёт вдвое, но не больше retry_max_sec."""
    return min(settings.retry_max_sec, settings.retry_base_sec * 2 ** min(attempt - 1, 100))


def process_once(engine: Engine, settings: NotificationSettings | None = None) -> int:
    """Отправляет до batch_size готовых сообщений и возвращает число попыток.

    Сообщения выключенных каналов остаются в очереди. Ошибка отправки записывается
    в сообщение, а ошибка самой базы прерывает работу: сервис перезапустится.
    """
    settings = settings or NotificationSettings()
    if not settings.enabled:
        return 0
    processed = 0
    # Сообщение об открытии этого же инцидента в этом же канале
    opened = aliased(Notification)
    opened_message = select(opened.id).where(
        opened.incident_id == Notification.incident_id,
        opened.channel == Notification.channel,
        opened.event == "opened",
    )
    # Закрытие можно отправлять, если открытие уже отправлено, окончательно не удалось
    # или его нет вовсе. Иначе ждём, чтобы «закрыт» не пришло раньше «открыт».
    ready_to_send = (
        (Notification.event == "opened")
        | ~exists(opened_message)
        | exists(opened_message.where(opened.status == "sent"))
        | exists(opened_message.where(opened.status == "failed", opened.next_attempt_at.is_(None)))
    )
    with worker_lock(engine) as conn, Session(conn, expire_on_commit=False) as session:
        # Процесс мог упасть во время последней попытки: такие сообщения
        # не должны навсегда остаться в статусе pending.
        session.execute(
            update(Notification)
            .where(
                Notification.channel.in_(settings.channel_names),
                Notification.status.in_(("pending", "failed")),
                Notification.attempts >= settings.max_attempts,
                Notification.next_attempt_at <= datetime.now(UTC),
            )
            .values(
                status="failed",
                next_attempt_at=None,
                error="Исчерпаны попытки доставки; подтверждение не получено",
            )
        )
        session.commit()
        for _ in range(settings.batch_size):
            now = datetime.now(UTC)
            row = session.scalar(
                select(Notification)
                .where(
                    Notification.channel.in_(settings.channel_names),
                    Notification.status.in_(("pending", "failed")),
                    Notification.attempts < settings.max_attempts,
                    Notification.next_attempt_at <= now,
                    ready_to_send,
                )
                .order_by(Notification.id)
                .limit(1)
                .with_for_update(of=Notification)
            )
            if row is None:
                break
            row.attempts += 1
            row.last_attempt_at = now
            row.status = "pending"
            row.next_attempt_at = now + timedelta(
                seconds=settings.timeout_sec + retry_delay(row.attempts, settings)
            )
            session.commit()  # попытка засчитана ещё до отправки
            try:
                deliver(row.channel, row.message, settings)
            except Exception as exc:  # текст исключения может содержать пароль или адрес webhook
                row.status = "failed"
                row.error = sanitized_error(exc)
                row.next_attempt_at = (
                    datetime.now(UTC) + timedelta(seconds=retry_delay(row.attempts, settings))
                    if row.attempts < settings.max_attempts
                    else None
                )
            else:
                row.status = "sent"
                row.sent_at = datetime.now(UTC)
                row.error = None
                row.next_attempt_at = None
            session.commit()
            processed += 1
    return processed


def main(argv: list[str] | None = None) -> int:
    """Запуск из консоли: по умолчанию работает постоянно, с --once один проход."""
    parser = argparse.ArgumentParser(description="Worker уведомлений dq-monitor")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Один пакет очереди")
    mode.add_argument("--loop", action="store_true", help="Непрерывный опрос очереди")
    args = parser.parse_args(argv)
    engine = None
    try:
        settings = NotificationSettings()
        if not settings.enabled:
            print("Уведомления выключены (NOTIFY_ENABLED=false)")
            return 0
        engine = meta_engine()
        while True:
            count = process_once(engine, settings)
            print(f"Попыток доставки: {count}", flush=True)
            if args.once:
                return 0
            time.sleep(settings.poll_interval_sec)
    except KeyboardInterrupt:
        return 0
    except WorkerInProgressError:
        print("Уже работает worker уведомлений", file=sys.stderr)
        return 1
    except Exception:
        # Текст ошибки настроек может содержать пароли, поэтому не выводим его
        print("Не удалось запустить worker: проверьте настройки и базу метаданных", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
