#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ключевые события стенда -> Svix (Standard Webhooks).

Svix сам подписывает запросы по Standard Webhooks, повторяет доставку при
ошибках и хранит журнал попыток; здесь только отправка сообщения через
`message.create`.

Переменные окружения:
    SVIX_API_KEY     — ключ API Svix (dashboard.svix.com). Пусто — вебхуки выключены.
    SVIX_APP_ID      — id/uid приложения Svix; по умолчанию "pult-bench"
                       (создаётся один раз через get_or_create).
    SVIX_SERVER_URL  — адрес API своего региона, необязательно.

Примеры:
    python -X utf8 tools/svix_webhooks.py --selftest
    python -X utf8 tools/svix_webhooks.py --event pult.diag --payload '{"crc_err": 2}'
"""
import argparse
import json
import os
import sys
import time

from svix import Svix, SvixOptions
from svix.models import ApplicationIn, MessageIn

APP_UID = "pult-bench"
APP_NAME = "Pult Encod Koda (стенд)"

# Проверочное событие; остальные типы (pult.diag, pult.proto_info,
# pult.link.timeout, pult.response) приходят из tools/ne_send.py.
EVENT_SELFTEST = "pult.selftest"


class WebhookSender:
    """Одно приложение Svix; на каждое событие — одно сообщение."""

    def __init__(self, api_key, app_id=None, server_url=None):
        options = SvixOptions(server_url=server_url) if server_url else SvixOptions()
        self._client = Svix(api_key, options)
        self.app_id = app_id or APP_UID
        # Приложение, заданное явно, уже существует — заводить его не нужно.
        self._auto_app = app_id is None
        self._app_ready = False

    @classmethod
    def from_env(cls):
        """Отправитель по окружению или None, если SVIX_API_KEY не задан."""
        api_key = os.environ.get("SVIX_API_KEY", "").strip()
        if not api_key:
            return None
        return cls(api_key,
                   app_id=os.environ.get("SVIX_APP_ID", "").strip() or None,
                   server_url=os.environ.get("SVIX_SERVER_URL", "").strip() or None)

    def _ensure_app(self):
        if self._app_ready:
            return
        self._client.application.get_or_create(
            ApplicationIn(name=APP_NAME, uid=self.app_id))
        self._app_ready = True

    def send(self, event_type, payload, event_id=None):
        """Послать событие. Сбой Svix не роняет стенд: вернёт None и напишет в stderr."""
        try:
            if self._auto_app:
                self._ensure_app()
            message = self._client.message.create(
                self.app_id,
                MessageIn(event_type=event_type, payload=payload,
                          event_id=event_id),
            )
            return message.id
        except Exception as exc:  # ключ, сеть, квота — пульт важнее вебхуков
            print("svix: %s не отправлено: %s" % (event_type, exc), file=sys.stderr)
            return None


def main():
    ap = argparse.ArgumentParser(
        description="Отправка ключевых событий стенда в Svix")
    ap.add_argument("--event", default=EVENT_SELFTEST,
                    help="тип события (по умолчанию %s)" % EVENT_SELFTEST)
    ap.add_argument("--payload", help="JSON-payload события")
    ap.add_argument("--selftest", action="store_true",
                    help="послать проверочное событие %s" % EVENT_SELFTEST)
    args = ap.parse_args()

    sender = WebhookSender.from_env()
    if sender is None:
        sys.exit("SVIX_API_KEY не задан в окружении — вебхуки выключены")

    if args.payload:
        try:
            payload = json.loads(args.payload)
        except ValueError as exc:
            sys.exit("--payload: не JSON (%s)" % exc)
        if not isinstance(payload, dict):
            sys.exit("--payload: нужен JSON-объект")
    else:
        payload = {"sent_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "source": "tools/svix_webhooks.py"}

    event = EVENT_SELFTEST if args.selftest else args.event
    message_id = sender.send(event, payload)
    if message_id is None:
        sys.exit(1)
    print("svix: %s -> message %s" % (event, message_id))


if __name__ == "__main__":
    main()