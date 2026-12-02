"""
«Екзамен» AI-асистента: проганяє типові запитання з assistant/exam/questions.json
через справжній Gemini і перевіряє відповіді.

Навіщо: після зміни прайсу, бази знань чи правил одразу видно, чи асистент
не почав відповідати неправильно. Таблиця Google не потрібна: замовлення клієнта
підставляються тестові.

Запуск (з папки репозиторію mini):
    Windows:  $env:GEMINI_API_KEY="..."; py tools/ai_exam.py
    Linux:    GEMINI_API_KEY=... python3 tools/ai_exam.py
Параметри:
    --only price-shirt,human   лише ці запитання
    --delay 7                  пауза між запитами, с (безкоштовний ключ має ліміт запитів на хвилину)
Результат: таблиця в консолі + файл exam_report.md. Код виходу 1, якщо є помилки рівня fail.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from assistant import brain  # noqa: E402

QUESTIONS = os.path.join(ROOT, "assistant", "exam", "questions.json")
PRICES = os.path.join(ROOT, "catalog", "prices.json")

DEMO_ORDERS = {
    "активні_замовлення": [
        {"номер": "ORD-3", "тип": "пральня", "дата": "2026-12-01 09:00", "статус": "Очікує",
         "речі": "Сорочка × 2, Пуховик короткий", "сума": "1282"},
        {"номер": "ATL-4", "тип": "ательє", "дата": "2026-11-03 10:00", "статус": "Нова",
         "речі": "Укоротити сукню", "сума": "Після огляду"},
    ],
    "останнє_завершене": {"номер": "ORD-2", "тип": "пральня", "дата": "08.09.2026", "статус": "✅ Виконано",
                          "речі": "Кофта, Світшот", "сума": "880"},
    "ще_завершених_раніше": 1,
    "знижка_pralnya_club_відсотків": 5,
    "сума_замовлень_грн": 4072,
}
NO_ORDERS = {"активні_замовлення": [], "останнє_завершене": None, "ще_завершених_раніше": 0,
             "знижка_pralnya_club_відсотків": 0, "сума_замовлень_грн": 0,
             "примітка": "У цього клієнта ще немає замовлень."}
FALLBACKS = (brain.FALLBACK_ERROR, brain.FALLBACK_NO_KEY, brain.FALLBACK_LIMIT)


def norm(text: str) -> str:
    """Нижній регістр, «1 250» -> «1250», однакові апострофи."""
    text = (text or "").lower().replace(" ", " ").replace("’", "'").replace("ʼ", "'")
    return re.sub(r"(?<=\d) (?=\d{3}\b)", "", text)


def check(case: dict, reply, tool_calls: int) -> list:
    """Список проблем (порожній — відповідь пройшла)."""
    problems = []
    text = norm(reply.text)
    for group in case.get("must", []):
        if not any(norm(v) in text for v in group):
            problems.append("немає: " + " / ".join(group))
    for bad in case.get("must_not", []):
        if norm(bad) in text:
            problems.append("зайве: " + bad)
    if "handoff" in case and bool(reply.handoff) != case["handoff"]:
        problems.append("передача адміну: " + ("очікували так" if case["handoff"] else "не потрібна, але є"))
    if case.get("tool") and tool_calls == 0:
        problems.append("не подивився замовлення (get_my_orders)")
    if case.get("buttons") and case["buttons"] not in reply.actions:
        problems.append("немає кнопки " + case["buttons"])
    if case.get("no_buttons") and reply.actions:
        problems.append("зайві кнопки: " + ", ".join(reply.actions))
    return problems


async def run_case(case: dict, prices: dict, n: int) -> tuple:
    calls = {"n": 0}
    orders = NO_ORDERS if case.get("orders") == "none" else DEMO_ORDERS

    async def runner(name, args):
        calls["n"] += 1
        return orders

    channel = case.get("channel", "bot")
    user = f"exam-{n}-{int(time.time())}"
    for prev in case.get("history", []):
        await brain.answer(prev, user, channel, prices, tool_runner=runner)
        await asyncio.sleep(ARGS.delay)
    reply = await brain.answer(case["q"], user, channel, prices, tool_runner=runner)
    if reply.text in FALLBACKS:
        return "error", ["збій виклику Gemini (заглушка)"], reply
    problems = check(case, reply, calls["n"])
    if not problems:
        return "ok", [], reply
    return case.get("level", "fail"), problems, reply


async def main():
    if not os.getenv("GEMINI_API_KEY"):
        print("Немає GEMINI_API_KEY у змінних середовища — екзамен пропущено.")
        return 0
    with open(QUESTIONS, encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    with open(PRICES, encoding="utf-8") as f:
        prices = json.load(f)
    if ARGS.only:
        wanted = set(ARGS.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]

    rows, counts = [], {"ok": 0, "warn": 0, "fail": 0, "error": 0}
    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌", "error": "💥"}
    errors_in_row = 0
    for n, case in enumerate(cases, 1):
        status, problems, reply = await run_case(case, prices, n)
        counts[status] += 1
        errors_in_row = errors_in_row + 1 if status == "error" else 0
        if errors_in_row >= 3:
            # найчастіше це вичерпаний ліміт ключа (429) — не палимо далі ліміт, яким користуються клієнти
            print("💥 3 збої поспіль (ймовірно, ліміт Gemini) — екзамен зупинено.", flush=True)
            rows.append(f"| 💥 | — | — | зупинено після 3 збоїв поспіль, перевірено {n} з {len(cases)} | — |")
            break
        print(f"{icons[status]} {case['id']}: {'; '.join(problems) or 'ok'}", flush=True)
        if status != "ok":
            answer = reply.text.replace("\n", " ").replace("|", "/")[:300]
            rows.append(f"| {icons[status]} | {case['id']} | {case['q']} | {'; '.join(problems)} | {answer} |")
        await asyncio.sleep(ARGS.delay)

    summary = (f"Екзамен AI-асистента ({os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')}): "
               f"{counts['ok']} ✅, {counts['warn']} ⚠️, {counts['fail']} ❌, {counts['error']} 💥 з {len(cases)}")
    report = [f"# {summary}", ""]
    if rows:
        report += ["| | id | Запитання | Проблема | Відповідь асистента |", "|---|---|---|---|---|"] + rows
    else:
        report.append("Усі відповіді пройшли перевірку.")
    text = "\n".join(report) + "\n"
    with open(os.path.join(ROOT, "exam_report.md"), "w", encoding="utf-8") as f:
        f.write(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    print("\n" + summary)
    too_many_errors = counts["error"] > max(2, len(cases) // 5)
    return 1 if counts["fail"] or too_many_errors else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Екзамен AI-асистента")
    parser.add_argument("--only", default="", help="id запитань через кому")
    parser.add_argument("--delay", type=float, default=float(os.getenv("AI_EXAM_DELAY", "7")))
    ARGS = parser.parse_args()
    sys.exit(asyncio.run(main()))
