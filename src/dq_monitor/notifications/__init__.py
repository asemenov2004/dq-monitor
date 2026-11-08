"""Уведомления об инцидентах по почте и в Mattermost.

Прогон записывает сообщения в таблицу notification (outbox.py), а отправляет их
отдельный процесс (worker.py):  python -m dq_monitor.notifications --once
Настройки отправки задаются переменными окружения с префиксом NOTIFY_.
"""
