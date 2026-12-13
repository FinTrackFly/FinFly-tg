"""Render the labeled receipt corpus in a target directory."""

import argparse
import json
import random
from datetime import date, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

STORES = (
    ("Лавка Берёза", "Продукты", ("Кефир", "Хлеб", "Яблоко")),
    ("Кафе Чайка", "Кафе и рестораны", ("Латте", "Булочка", "Чай")),
    ("Аптека Клевер", "Здоровье и аптеки", ("Бинт", "Пластырь", "Йод")),
    ("Заправка Север", "Авто и АЗС", ("Бензин АИ-95", "Антифриз")),
    ("Стиль", "Одежда и обувь", ("Кеды", "Носки", "Футболка")),
    ("Сад и Дом", "Дом и ремонт", ("Кисть", "Шпатель", "Морилка")),
)
CURRENCIES = ("RUB", "USD", "EUR", "GBP", "CNY", "KZT")
BANK_PATTERNS = (
    ("Зачисление стипендии", "income", "Доход"),
    ("Заработная плата за октябрь", "income", "Доход"),
    ("Входящий перевод от Ивана", "income", "Доход"),
    ("Исходящий перевод для Анны", "expense", "Другое"),
    ("Перевод между своими счетами", "own_transfer", "Свой перевод"),
    (
        "Возврат покупки, категория исходного расхода: Продукты",
        "refund",
        "Продукты",
    ),
    ("Перевод, счёт ••1234", None, None),
    ("Оплата, магазин Лавка Берёза, кефир", "expense", "Продукты"),
)
FONT_NAMES = ("DejaVuSansMono", "DejaVuSans", "DejaVuSerif")


def major(minor):
    return f"{minor // 100}.{minor % 100:02d}"


def render(lines, destination, rng, fonts):
    font = ImageFont.truetype(
        str(fonts / (rng.choice(FONT_NAMES) + ".ttf")), rng.randint(16, 23)
    )
    paper = Image.new("L", (485, len(lines) * 32 + 65), rng.randint(224, 253))
    draw = ImageDraw.Draw(paper)
    for index, line in enumerate(lines):
        draw.text(
            (40, 35 + index * 32), line, fill=rng.randint(10, 70), font=font
        )
    paper = paper.rotate(
        rng.uniform(-5, 5),
        expand=True,
        fillcolor=194,
        resample=Image.BICUBIC,
    )
    if rng.random() < 0.3:
        paper = paper.filter(ImageFilter.GaussianBlur(radius=0.65))
    paper.convert("RGB").save(destination, quality=rng.randint(58, 95))


def generate(root, fonts):
    images = root / "images"
    images.mkdir(parents=True, exist_ok=True)
    records = []
    for split, count, seed in (
        ("dev", 96, 5124),
        ("control", 24, 38109),
        ("control2", 24, 56681),
    ):
        rng = random.Random(seed)
        for index in range(count):
            merchant, category, products = STORES[index % len(STORES)]
            code = CURRENCIES[(index // 3) % len(CURRENCIES)]
            day = date(2026, 9, 20) + timedelta(days=rng.randrange(75))
            prices = [rng.randrange(1500, 34000) for _ in products]
            total = sum(prices)
            name = f"{split}-{index + 1:03}.jpg"
            lines = [
                merchant,
                "Кассовый чек",
                day.strftime("%d.%m.%Y"),
                "-" * 23,
                *[
                    f"{item} x1   {major(price)}"
                    for item, price in zip(products, prices, strict=True)
                ],
                "-" * 23,
                f"ИТОГ   {major(total)} {code}",
                "Оплата картой",
            ]
            if index % 4 == 2:
                discount = rng.randrange(100, 800)
                total -= discount
                lines.insert(-2, f"СКИДКА  {major(discount)}")
                lines[-2] = f"К ОПЛАТЕ   {major(total)} {code}"
            render(lines, images / name, rng, fonts)
            records.append(
                {
                    "id": name.removesuffix(".jpg"),
                    "split": split,
                    "image": f"images/{name}",
                    "amount_minor": total,
                    "date": day.isoformat(),
                    "currency": code,
                    "category": category,
                    "kind": "expense",
                }
            )
    bank = []
    for split in ("dev", "control", "control2"):
        for index, (pattern, kind, category) in enumerate(BANK_PATTERNS):
            day = None if index == 7 else f"2026-10-{5 + index:02}"
            code = CURRENCIES[index % len(CURRENCIES)]
            factor = {"dev": 2, "control": 3, "control2": 7}[split]
            value = (index + factor) * 21737
            if split == "control2":
                pattern = "Уведомление банка · " + pattern
                code = CURRENCIES[(index + 2) % len(CURRENCIES)]
                day = day and day.replace("-10-", "-11-")
            bank.append(
                {
                    "id": f"bank-{split}-{index + 1:02}",
                    "split": split,
                    "text": (
                        f"{pattern}. {major(value)} {code}. {day or ''}"
                    ).strip(),
                    "date": day,
                    "kind": kind,
                    "category": category,
                    "amount_minor": value,
                    "currency": code,
                }
            )
    demo = {
        "id": "demo-no-date",
        "split": "dev",
        "image": "images/demo-no-date.jpg",
        "date": "2026-11-18",
        "amount_minor": 23500,
        "currency": "RUB",
        "category": "Продукты",
        "kind": "expense",
    }
    # The paper starts below the line that originally contained the date.
    render(
        [
            "Лавка Берёза",
            "Кассовый чек",
            "Хлеб x1   85.00",
            "Кефир x1   150.00",
            "ИТОГ   235.00 RUB",
            "Оплата картой",
        ],
        root / demo["image"],
        random.Random(391),
        fonts,
    )
    for name, entries in (
        ("receipts", records),
        ("bank", bank),
        ("demo", [demo]),
    ):
        content = "\n".join(
            json.dumps(row, ensure_ascii=False) for row in entries
        )
        (root / f"{name}.jsonl").write_text(content + "\n", encoding="utf-8")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    cli.add_argument(
        "--fonts", type=Path, default=Path("/usr/share/fonts/truetype/dejavu")
    )
    args = cli.parse_args()
    generate(args.output, args.fonts)
