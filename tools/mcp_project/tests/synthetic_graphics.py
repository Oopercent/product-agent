"""Три синтетических изображения для проверок описания графики.

Рисуются без сторонних библиотек (PNG через zlib), детерминированно. Подписей на картинках
нет: названия и числа — в converter_text, как у конвертера, который передаёт извлечённый
текст страницы. Данные вымышленные.
"""
from __future__ import annotations

import struct
import zlib

WHITE, BLACK = (255, 255, 255), (0, 0, 0)
BLUE, GREY, ORANGE = (40, 90, 200), (200, 200, 200), (230, 140, 30)


class Canvas:
    def __init__(self, w: int, h: int, bg=WHITE):
        self.w, self.h = w, h
        self.px = bytearray(bytes(bg) * (w * h))

    def rect(self, x0, y0, x1, y1, color):
        x0, x1 = max(0, min(x0, x1)), min(self.w, max(x0, x1))
        y0, y1 = max(0, min(y0, y1)), min(self.h, max(y0, y1))
        row = bytes(color) * (x1 - x0)
        for y in range(y0, y1):
            i = (y * self.w + x0) * 3
            self.px[i:i + len(row)] = row

    def frame(self, x0, y0, x1, y1, color, t=3):
        self.rect(x0, y0, x1, y0 + t, color)
        self.rect(x0, y1 - t, x1, y1, color)
        self.rect(x0, y0, x0 + t, y1, color)
        self.rect(x1 - t, y0, x1, y1, color)

    def arrow_right(self, x0, x1, y, color, t=4, head=14):
        self.rect(x0, y - t // 2, x1 - head, y + t // 2, color)
        for k in range(head):
            self.rect(x1 - head + k, y - (head - k), x1 - head + k + 1, y + (head - k), color)

    def png(self) -> bytes:
        raw = b"".join(b"\x00" + bytes(self.px[y * self.w * 3:(y + 1) * self.w * 3])
                       for y in range(self.h))

        def chunk(tag, data):
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def bar_chart(w=1200, h=800) -> bytes:
    c = Canvas(w, h)
    left, bottom, top = 120, h - 100, 80
    c.rect(left, top, left + 4, bottom, BLACK)            # ось Y
    c.rect(left, bottom, w - 60, bottom + 4, BLACK)       # ось X
    for k in range(1, 5):                                 # линии сетки
        y = bottom - k * (bottom - top) // 5
        c.rect(left + 4, y, w - 60, y + 1, GREY)
    values = [12, 18, 15, 22]
    span = (w - 60 - left) // len(values)
    for i, v in enumerate(values):
        x = left + 40 + i * span
        c.rect(x, bottom - v * (bottom - top) // 25, x + span - 80, bottom, BLUE)
    return c.png()


def table(w=1200, h=700) -> bytes:
    c = Canvas(w, h)
    x0, y0, x1, y1 = 80, 80, w - 80, h - 80
    c.rect(x0, y0, x1, y0 + (y1 - y0) // 4, (220, 230, 245))  # шапка
    c.frame(x0, y0, x1, y1, BLACK)
    for k in range(1, 4):
        y = y0 + k * (y1 - y0) // 4
        c.rect(x0, y, x1, y + 2, BLACK)
    for k in range(1, 3):
        x = x0 + k * (x1 - x0) // 3
        c.rect(x, y0, x + 2, y1, BLACK)
    return c.png()


def flow_diagram(w=1400, h=500) -> bytes:
    c = Canvas(w, h)
    boxes = [(80, 160, 400, 340), (540, 160, 860, 340), (1000, 160, 1320, 340)]
    for b in boxes:
        c.rect(b[0], b[1], b[2], b[3], (235, 245, 235))
        c.frame(*b, BLACK)
    c.arrow_right(400, 540, 250, ORANGE)
    c.arrow_right(860, 1000, 250, ORANGE)
    return c.png()


ITEMS = [
    {"id": "synthetic-chart", "make": bar_chart,
     "text": "Рисунок 1. Выручка вымышленной сети «Тест-Плюс» по кварталам, млн руб.: "
             "I кв. — 12; II кв. — 18; III кв. — 15; IV кв. — 22. Источник: вымышленные данные."},
    {"id": "synthetic-table", "make": table,
     "text": "Таблица 1. Сроки доставки вымышленного перевозчика. Столбцы: Регион, Срок, "
             "Перевозчик. Строки: Москва — 1 день — «Тест-Логистик»; Казань — 3 дня — "
             "«Тест-Логистик»; Новосибирск — 6 дней — «Тест-Сибирь»."},
    {"id": "synthetic-flow", "make": flow_diagram,
     "text": "Схема 1. Обработка заказа в вымышленном магазине: Приём заказа → Проверка "
             "оплаты → Отгрузка со склада."},
]


def items() -> list[dict]:
    return [{"id": x["id"], "text": x["text"], "data": x["make"]()} for x in ITEMS]
