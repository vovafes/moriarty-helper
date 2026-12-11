"""Complaint helper: marker parsing, buttons, form limits, drafting. Run: python -m tests.test_complaints"""
import asyncio
import json
import os
import tempfile

os.chdir(tempfile.mkdtemp())  # laws.sqlite / laws_usage.json resolve relative to cwd

import complaints as C  # noqa: E402
import laws_module as L  # noqa: E402

# служебная строка вырезается из ответа и превращается в варианты подачи (по порядку, без дублей)
assert C.extract_marker("Разбор.\n\n[[ЖАЛОБА: суд, прокуратура]]") == ("Разбор.", ["sud", "prok"])
assert C.extract_marker("Разбор.\n[[жалоба: Админ; админ]]\nУдачи") == ("Разбор.\n\nУдачи", ["admin"])
assert C.extract_marker("Разбор без жалобы") == ("Разбор без жалобы", [])
assert C.extract_marker("Разбор [[ЖАЛОБА: что-то]]") == ("Разбор", [])  # неизвестный вариант — без кнопок
assert "[[ЖАЛОБА" in L.SYSTEM_PROMPT and "[[ЖАЛОБА" in L.SYSTEM_PROMPT_CORE

# у каждого вида подачи есть всё, что нужно карточке и форме
for key, v in C.VENUES.items():
    for f in ("marker", "emoji", "button", "title", "modal_title", "where", "topic", "forum_url", "deadline",
              "template", "filename", "accused_label"):
        assert v.get(f) is not None, (key, f)
    assert len(v["modal_title"]) <= 45 and len(v["accused_label"]) <= 45, key
assert "90 часов" in C.VENUES["sud"]["deadline"]


async def ui_checks():
    view = C.buttons_view(["prok", "sud"], 111, 222)
    ids = [i.custom_id for i in view.children]
    assert ids == ["cmp:prok:111:222", "cmp:sud:111:222"], ids
    assert view.children[0].item.style.name == "primary" and view.children[1].item.style.name == "secondary"
    assert C.buttons_view([], 1, 2) is None
    import re
    m = re.fullmatch(C.ComplaintButton.__discord_ui_compiled_template__, "cmp:admin:5:6")
    btn = await C.ComplaintButton.from_custom_id(None, None, m)
    assert (btn.venue, btn.author_id, btn.question_msg_id) == ("admin", 5, 6)
    # форма: лимиты Discord (≤5 полей, подписи ≤45), описание подставлено из вопроса
    for venue in C.VENUES:
        modal = C.ComplaintModal(venue, 222, "меня обыскали без причины")
        assert len(modal.children) == 5
        assert all(len(c.text) <= 45 and len(c.description or "") <= 100 for c in modal.children)
        assert modal.what.default == "меня обыскали без причины"
    modal = C.ComplaintModal("sud", 222, "")
    assert modal.what.default is None
    # форма уточнений: вопросы модели, подсказки обрезаются под лимиты Discord
    data = {"questions": [{"label": "Жетон сотрудника? " * 5, "hint": "подсказка " * 30}]}
    clarify = C.ClarifyModal(C.ClarifyView("sud", 222, {}, data, "m", 111))
    (lbl,) = clarify.children
    assert len(lbl.text) <= 45 and len(lbl.description) <= 100

asyncio.run(ui_checks())

# черновик: модель получает шаблон, кодексы, данные игрока и схему JSON; лишние вопросы обрезаются
seen = {}


async def fake_ask(messages, model, schema=None):
    seen["system"], seen["user"], seen["schema"] = messages[0]["content"], messages[1]["content"], schema
    return json.dumps({
        "document": "[B]Данные истца:[/B] John_Smith", "topic_title": "Исковое заявление №…",
        "summary": "Подаём в суд.", "articles": ["ст. 15.1 УАК — превышение полномочий"],
        "checklist": ["Скрин паспорта"],
        "questions": [{"label": f"Вопрос {i}", "hint": "?"} for i in range(7)],
    }), None, {"input_tokens": 10, "output_tokens": 5, "cached_tokens": 0}, "gemini-3.5-flash"

L._ask_gemini = fake_ask
fields = {"Заявитель (имя, паспорт, телефон)": "John_Smith, 123", "Ответчик / нарушитель": "LSPD",
          "Дата и время": "11.12.2026 21:30", "Что произошло": "обыскали машину без причины",
          "Доказательства и чего добивается игрок": ""}
data, model = asyncio.run(C.draft("sud", fields, "john"))
assert seen["schema"] is C.DRAFT_SCHEMA and "ПРОСЬБА К ФЕДЕРАЛЬНОМУ СУДУ" in seen["system"]
assert "Discord игрока: john" in seen["system"] and "John_Smith, 123" in seen["user"]
assert "строго по образцу «Исковое заявление №…»" in seen["system"]
assert len(data["questions"]) == C.MAX_QUESTIONS and model == "gemini-3.5-flash"
# второй проход (после уточнений) — без вопросов, ответы игрока переданы модели
data, _ = asyncio.run(C.draft("prok", fields, "john", [("Жетон?", "4512")], allow_questions=False))
assert data["questions"] == [] and "Уточнение «Жетон?»: 4512" in seen["user"]
assert "ПРОШЕНИЯ К ПРОКУРАТУРЕ" in seen["system"] and "questions — пустой список" in seen["system"]

# Gemini получает схему ответа как JSON-режим
payload = L._gemini_payload([{"role": "user", "content": "x"}], "gemini-3.5-flash", schema=C.DRAFT_SCHEMA)
assert payload["generationConfig"]["responseMimeType"] == "application/json"
assert payload["generationConfig"]["responseSchema"] is C.DRAFT_SCHEMA

# карточка результата влезает в лимиты Discord
class U:
    mention = "<@1>"

e = C.result_embed("sud", {"summary": "x" * 5000, "articles": ["a" * 300] * 10, "checklist": ["c"],
                           "topic_title": "Исковое заявление №…"}, U(), "m")
assert len(e) <= 6000 and all(len(f.value) <= 1024 for f in e.fields)
print("complaints tests OK")
