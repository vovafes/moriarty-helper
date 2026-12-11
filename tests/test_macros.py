"""Game macros: bm2 encode/decode, old base64 format, answer blocks → code. Run: python -m tests.test_macros"""
import os
import tempfile

os.chdir(tempfile.mkdtemp())  # laws.sqlite / laws_usage.json resolve relative to cwd

import laws_module as L  # noqa: E402
import macros as M  # noqa: E402

# настоящий макрос из игры: собираем символ в символ так же, как игра
SEARCH_CODE = ("bm2:NoIkeCCIwgjSIIgiCFwgIA0xQGMAWBDALgfQE4AOuAJgPZKiDYIIAwggQiCCsIHDILwgUDABIPwgDgAiCDiIPTiAOEA4sagFhAG"
               "dKGJodegYRARAOhABddchAYcBYgFsAppRBdegPhBAoiCBuEAtcaNgBQ0AlB0BMIHysthgThAOUV9ANhBfAJg7UQspYIlZfgY7Lzh5cXM"
               "LOmEPDS1QQjIAGwBLVCNcAGcjTHwMSk1NIA")
SEARCH = ("Обыск", [("chat_rp_do", ["Латексные перчатки надеты на руки."]),
                    ("chat_rp_me", ["прохлопал(а) верхний и нижний слои одежды человека напротив"]),
                    ("police_search", [])])
assert M.decode(SEARCH_CODE) == SEARCH
assert M.encode(*SEARCH) == SEARCH_CODE

# старый формат (base64, шаги объектами) — читаем
BADGE = ("WyLQltC10YLQvtC9IixbeyJpZCI6ImNoYXRfcnBfZG8iLCJwYXJhbXMiOlsi0J3QsCDQs9GA0YPQtNC4INC30LDQutGA0LXQv9C70LXQ"
         "vSDQttC10YLQvtC9IFtMU1BEIHwg0J7RgtC00LXQuyB8IOKEllhYWFggfCDQmNC90LjRhtC40LDQu9GLXS4iXX1dXQ==")
assert M.decode(BADGE) == ("Жетон", [("chat_rp_do", ["На груди закреплен жетон [LSPD | Отдел | №XXXX | Инициалы]."])])
assert M.decode("bm2:!!!") is None and M.decode("aGVsbG8=") is None and M.decode("") is None

# всё, что собираем, разбирается обратно — в том числе длинное, повторы и эмодзи
for name, steps in [SEARCH, ("Рация 😀", [("chat_def", ["Построение на БП через 5 минут!"])] * 50),
                    ("A", [("chat_rp_me", ["x" * 3000])])]:
    assert M.decode(M.encode(name, steps)) == (name, steps), name

# коды в сообщении игрока: вырезаются из вопроса, шаги уходят модели блоком
q, block = M.replace_codes(f"что делает {SEARCH_CODE} и {BADGE}?")
assert q == "что делает (макрос «Обыск») и (макрос «Жетон»)?", q
assert "/do Латексные перчатки" in block and "!обыск" in block and "[[МАКРОС: Жетон]]" in block
assert M.replace_codes("просто вопрос про ст. 12.8") == ("просто вопрос про ст. 12.8", None)
assert M.step_text("radio_x", ["тест"]) == "[radio_x] тест"

assert M.is_request("дай макрос на миранду") and M.is_request("скинь бинд на эвакуатор")
assert not M.is_request("какой штраф за скорость")

# ответ модели → текст без блока + макрос; неизвестные строки не попадают в код
answer = ("Вот макрос, включай при задержании.\n\n[[МАКРОС: Миранда]]\n"
          "/say Вы имеете право хранить молчание.\n1. /me достал(а) наручники\n/r 10-4\n!обыск\n"
          "[[/МАКРОС]]\n\nУдачи!")
clean, found = M.extract(answer)
assert clean == "Вот макрос, включай при задержании.\n\nУдачи!", clean
assert found == [{"name": "Миранда", "steps": [("chat_def", ["Вы имеете право хранить молчание."]),
                                                ("chat_rp_me", ["достал(а) наручники"]),
                                                ("police_search", [])],
                  "skipped": ["/r 10-4"]}], found
assert M.extract("без макроса") == ("без макроса", [])
assert M.extract("[[МАКРОС: Пусто]]\nничего\n[[/МАКРОС]]")[1] == []

# карточка и код
emb = M.preview_embeds(found[0], L._split_answer)
assert emb[0].title == "🎬 Макрос: Миранда" and "`1.` /say Вы имеете" in emb[0].description
assert emb[-1].fields[0].name == "⚠️ Не вошло в код"
msg = M.code_message(found[0])
assert msg["content"].startswith("bm2:") and M.decode(msg["content"])[0] == "Миранда"
big = {"name": "Много/шагов", "steps": [("chat_rp_me", [f"шаг {i} " + "текст" * i]) for i in range(150)],
       "skipped": []}
msg = M.code_message(big)
assert "file" in msg and msg["file"].filename == "Много_шагов.txt"

assert "[[МАКРОС" in L.SYSTEM_PROMPT and "[[МАКРОС" in L.SYSTEM_PROMPT_CORE
assert L._join_blocks(None, "b") == "b" and L._join_blocks("a", "b") == "a\n\nb" and L._join_blocks(None) is None

print("test_macros: OK")
