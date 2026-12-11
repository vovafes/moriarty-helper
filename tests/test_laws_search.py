"""Assistant retrieval: article numbers, document aliases, labels. Run: python -m tests.test_laws_search"""
import asyncio
import os
import sqlite3
import tempfile

os.chdir(tempfile.mkdtemp())  # laws.sqlite is resolved relative to cwd

import laws_module as L  # noqa: E402

conn = sqlite3.connect(L.DB_FILE)
conn.executescript("""
CREATE TABLE laws (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id INT, law_name TEXT,
    article_code TEXT, body TEXT, url TEXT, scraped_at TEXT);
CREATE VIRTUAL TABLE laws_fts USING fts5(law_name, article_code, body, content='laws', content_rowid='id',
    tokenize='unicode61 remove_diacritics 0');
CREATE TRIGGER laws_ai AFTER INSERT ON laws BEGIN
  INSERT INTO laws_fts(rowid, law_name, article_code, body) VALUES (new.id, new.law_name, new.article_code, new.body);
END;
""")
rows = [
    ("Дорожный кодекс (ПДД)", "Статья 17.1", "Статья 17.1 Запрещено ездить на самокатах по дорогам."),
    ("Правила и обязанности лидеров", "17.1", "17.1 Лидеру доступна замена транспорта."),
    ("Уголовно-административный кодекс", "12.8", "12.8 Незаконное хранение оружия. Штраф $5000."),
    ("Уголовно-административный кодекс", "3.10 ч.1", "3.10 Не является преступлением ... часть первая"),
    ("Уголовно-административный кодекс", "3.10 ч.2", "продолжение статьи 3.10"),
    ("Процессуальный кодекс", "1.1", "1.1 Общие положения процесса."),
]
conn.executemany("INSERT INTO laws(thread_id, law_name, article_code, body, url, scraped_at) VALUES (1,?,?,?, 'u', 't')", rows)
conn.commit()
conn.close()


def search(q):
    return asyncio.run(L.search_laws(q))


def names(res):
    return [(r["law_name"], r["article_code"]) for r in res]


# bare number: every document that has it, no FTS noise
assert {n for n, _ in names(search("17.1"))} == {"Дорожный кодекс (ПДД)", "Правила и обязанности лидеров"}
# number + alias: only that document, and a missing article is stated, not guessed
r = search("что за статья 17.1 УАК")
assert len(r) == 1 and "нет пункта 17.1" in r[0]["body"], r
# alias + number finds all parts of a long article
assert [c for _, c in names(search("3.10 уак"))] == ["3.10 ч.1", "3.10 ч.2"]
# alias without number narrows the FTS to the document
assert names(search("хранение оружия по УАК"))[0] == ("Уголовно-административный кодекс", "12.8")
# ambiguous short alias ("пк") without a number is just a word, not a document filter
assert L._search_sync("оружие пк", 5)[0]["law_name"] == "Уголовно-административный кодекс"  # not forced into ПК
# labels
assert L._ref_label("Уголовно-административный кодекс", "3.10 ч.2") == "ст. 3.10 УАК (продолжение, часть 2)"
assert L._ref_label("Дорожный кодекс (ПДД)", "Статья 31") == "ст. 31 ДК"
assert L._ref_label("Правила и обязанности лидеров", "17.1") == "п. 17.1"
assert L._ref_label("Закон «О СМИ»", "(преамбула)") == "Закон «О СМИ» — (преамбула)"
print("laws search tests OK")


# Ссылка на непрочитанную тему ведёт на …/unread: такие темы обход раньше терял (и удалял из базы)
import update_laws as U  # noqa: E402

assert U.THREAD_LINK_RE.match("/threads/obshchiye-pravila-proyekta.3414615/unread")
assert U.THREAD_LINK_RE.match("/threads/pravila-reidov.3410054/post-10139768")
assert U.THREAD_LINK_RE.match("/threads/pravila-foruma.3413472/")
assert not U.THREAD_LINK_RE.match("/threads/pravila-foruma.3413472/page-2")
print("thread links: OK")


# ── Gemini ────────────────────────────────────────────────────────────────────
# полный текст кодексов из базы: только CORE_DOCS, по порядку, со ссылкой на тему
core = L._core_text_sync()
assert "══════ Уголовно-административный кодекс ══════" in core and "12.8 Незаконное хранение" in core
assert "Дорожный кодекс" not in core and core.index("12.8") < core.index("3.10 Не является")
assert L.core_system_prompt().startswith(L.SYSTEM_PROMPT_CORE)

# длинный ответ режется по абзацам, каждый кусок влезает в карточку Discord
long_answer = "\n\n".join(f"### Раздел {i}\n" + "слово " * 300 for i in range(6))
parts = L._split_answer(long_answer, limit=4000)
assert len(parts) > 1 and all(len(p) <= 4000 for p in parts)
assert "".join(p.replace("\n", "") for p in parts) == long_answer.replace("\n", "")
assert L._split_answer("x" * 9000, limit=4000) == ["x" * 4000, "x" * 4000, "x" * 1000]
embeds = L._answer_embeds("q", long_answer, [], "gemini-3.5-flash")
assert all(sum(len(e) for e in b) <= 6000 for b in L._embed_batches(embeds))

# ответ Gemini: «мысли» модели не попадают в текст, кэш учитывается
text, usage = L._gemini_answer({"candidates": [{"content": {"parts": [
    {"text": "думаю...", "thought": True}, {"text": "Ответ"}]}}],
    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 5, "thoughtsTokenCount": 7,
                      "cachedContentTokenCount": 90}})
assert text == "Ответ" and usage == {"input_tokens": 100, "output_tokens": 12, "cached_tokens": 90}

# перегруженная модель (503) → следующая из цепочки; лимит ключа (429) → следующий ключ
calls = []


async def fake_generate(key, model, payload, timeout=0):
    calls.append((key, model))
    if model == "gemini-3.5-flash":
        raise L.GeminiError(503, "high demand")
    if key == "k1":
        raise L.GeminiError(429, "quota")
    return {"candidates": [{"content": {"parts": [{"text": "ок"}]}}], "usageMetadata": {}}

os.environ["GEMINI_API_KEYS"] = "k1,k2"
L.gemini_generate = fake_generate
answer, _, _, used = asyncio.run(L._ask_gemini([{"role": "user", "content": "?"}], "gemini-3.5-flash"))
assert (answer, used) == ("ок", "gemini-2.5-flash"), (answer, used)
assert calls == [("k1", "gemini-3.5-flash"), ("k1", "gemini-2.5-flash"), ("k2", "gemini-2.5-flash")], calls
assert L._provider_of("gemini-3.5-flash") == "gemini" and L._provider_of("gpt-oss:120b") == "ollama"
print("gemini: OK")
