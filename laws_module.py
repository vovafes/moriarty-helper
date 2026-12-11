"""
laws_module.py — Discord-интеграция ассистента семьи: законы Murrieta + игровая вики.

Подключается к main.py через setup_laws(bot).

Реагирует на упоминание бота: «@Moriarty какая статья за нелегальное оружие?»,
«@Moriarty как работает война семей?»
→ FTS5-поиск по laws.sqlite (таблицы laws — законы, wiki — вики gta5rp)
→ топ-N чанков отдаются в LLM → ответ в тот же канал.

LLM: Gemini (GEMINI_API_KEY из Google AI Studio) — основной. Ему вдобавок к найденным выдержкам
отдаются ЦЕЛИКОМ основные кодексы (CORE_DOCS: УАК, ПК, Конституция, ~44 тыс. токенов): так он
разбирает описанные игроком ситуации, а не только вопросы «что за статья». Начало запроса
(инструкция + кодексы) одинаковое, поэтому Gemini кэширует его сам и повторные запросы дешевле.
Модель перегружена (503) или не успела — берётся следующая из GEMINI_FALLBACKS.
Запасные провайдеры (без полных кодексов — у них маленькие лимиты): Ollama (ключи из llm_keys.py,
настраиваются в веб-панели) и Groq (GROQ_API_KEY).

Команды:
    /токены           — расход токенов и статус лимитов (для роли «Семья Moriarty»)
    /закон_роль @роль — настроить роль с доступом к ассистенту (только админ)
    /закон_модель X   — переключить модель (только админ)
    /закон_тест ...   — служебная команда: задать вопрос напрямую (только админ)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import discord
from discord import app_commands

import complaints
import events_feed
import forum_auth
import llm_keys
import macros

FORUM_LAWS_URL = "https://forum.gta5rp.com/forums/zakonodatelnaja-baza.1732/"
DB_FILE = "laws.sqlite"
CONFIG_FILE = "laws_config.json"
USAGE_FILE = "laws_usage.json"

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "https://ollama.com").rstrip("/")
OLLAMA_MODELS = {"gpt-oss:120b", "gpt-oss:20b"}
GROQ_MODELS = {
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "qwen/qwen3-32b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
}
GEMINI_HOST = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MODELS = {"gemini-3.5-flash", "gemini-2.5-flash", "gemini-flash-latest", "gemini-3.8-flash",
                 "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"}
# После выбранной модели пробуем эти (по порядку), если она перегружена (503/429/5xx) или не успела.
# gemini-2.5-flash у Google сейчас отвечает лёгкой моделью: ~5 с вместо 15–60, качество приличное.
# Лёгкие (lite) — последний рубеж: на бесплатном ключе бывает, что перегружены сразу обе основные.
GEMINI_FALLBACKS = ["gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
GEMINI_TIMEOUT = 25          # на одну модель (обычно 11–16 с); дольше — значит перегружена, берём следующую
GEMINI_MAX_OUTPUT = 8192     # вместе с «мышлением» модели
ALLOWED_MODELS = GEMINI_MODELS | OLLAMA_MODELS | GROQ_MODELS

DEFAULT_MODEL = "gemini-3.5-flash"
GROQ_FALLBACK_MODEL = "openai/gpt-oss-120b"
OLLAMA_FALLBACK_MODEL = "gpt-oss:120b"

# Кодексы, которые Gemini получает целиком в каждом запросе (точные law_name из laws.sqlite).
CORE_DOCS = (
    "Уголовно-административный кодекс",
    "Процессуальный кодекс",
    "Конституция Штата Сан-Андреас",
)

TOP_K = 12
MAX_PER_KIND = 8  # не даём одному источнику (законы/вики) занять весь топ
MAX_QUESTION_LEN = 1800
MAX_ANSWER_TOKENS = 1500
OLLAMA_NUM_PREDICT = 2500  # gpt-oss тратит часть лимита на рассуждение
LLM_TIMEOUT = 90

_PROMPT_HEAD = (
    "Ты — юрист и наставник семьи Moriarty на сервере №20 Murrieta проекта GTA5RP (RAGE Multiplayer). "
    "Тебя тегают в Discord игроки семьи: кто-то спрашивает про статью, кто-то описывает, что с ним "
    "случилось, а новички спрашивают, как устроена игра.\n\n"
    "КАК ГОВОРИТЬ:\n"
    "• На «ты», живо и по-человечески — как опытный старший товарищ, который реально разбирается и "
    "хочет помочь. Без канцелярита и без пересказа вопроса. Без мата, блатного жаргона и оскорблений "
    "кого-либо, включая сотрудников гос. структур (никаких «мусоров» и «шмона»).\n"
    "• Начинай с главного: прямой ответ в 1–2 предложениях, потом подробности.\n"
    "• Оформление для Discord: короткие абзацы, **жирным** — ключевое, списки. Заголовки «### » — только "
    "в разборе ситуации. Без таблиц.\n"
    "• Длина по вопросу: простой вопрос — 2–6 предложений; разбор ситуации — подробно, но не больше "
    "~2500 символов.\n\n"
    "ТРИ ВИДА ВОПРОСОВ:\n"
    "1. Про норму («что за 12.8», «какой штраф за…») — суть своими словами, ссылка, короткая цитата, "
    "если важна точная формулировка, и наказание/штраф.\n"
    "2. Игрок описывает ситуацию (задержали, обыскали, оштрафовали, напали, он сам что-то сделал) — "
    "разбери по разделам:\n"
    "### Что произошло по закону\n"
    "### Кто что нарушил — и сотрудник, и сам игрок; честно, не выгораживай своего\n"
    "### Твои права\n"
    "### Что делать — пронумерованные шаги: что требовать на месте, что сохранить (видео/откат, имя "
    "и жетон сотрудника, время), куда и в какой срок жаловаться\n"
    "### Чем рискуешь\n"
    "Если вывод зависит от факта, которого нет в описании (была ли маска, был ли ордер, гос или "
    "гражданский), коротко разбери оба варианта и в конце задай 1–2 уточняющих вопроса.\n"
    "3. Про игру (механика, работа, фракция, как что сделать) — объясни как новичку, по шагам, с "
    "цифрами из вики.\n\n"
)

_PROMPT_SOURCES_CORE = (
    "ИСТОЧНИКИ:\n"
    "• В конце этой инструкции — ПОЛНЫЙ текст основных кодексов Murrieta (УАК, Процессуальный кодекс, "
    "Конституция). В сообщении игрока — пронумерованные выдержки из остальных законов, правил сервера и "
    "проекта и игровой вики, найденные поиском по его вопросу.\n"
)
_PROMPT_SOURCES_EXCERPTS = (
    "ИСТОЧНИКИ:\n"
    "• В сообщении игрока — пронумерованные выдержки из законов, правил сервера и проекта и игровой "
    "вики, найденные поиском по его вопросу. Они могут быть неполными.\n"
)

_PROMPT_RULES = (
    "• Заголовок выдержки: [номер] [Закон|Вики] Документ · ст./п. X.Y. «X.Y» — номер статьи или пункта "
    "ВНУТРИ этого документа; один и тот же номер есть в разных документах и значит в каждом своё. "
    "Пометка «ч.2» у номера — продолжение длинной статьи, а не отдельная статья.\n"
    "• Сокращения: УАК — Уголовно-административный кодекс, ПК — Процессуальный, ДК/ПДД — Дорожный, "
    "ТК — Трудовой, СК — Судебный.\n\n"
    "ТОЧНОСТЬ:\n"
    "• Опирайся ТОЛЬКО на эти тексты. Номера статей, сроки, суммы, КД бери только оттуда и не "
    "выдумывай. Если ответа в текстах нет — прямо скажи, чего именно не хватает, и посоветуй "
    "проверить на форуме; если нашёл часть — скажи, что нашёл и чего нет.\n"
    "• Ссылка на норму: «ст. 12.8 УАК», «ст. 3 гл. V ПК», «п. 17.1 Правил лидеров» — сначала «ст.»/«п.», "
    "затем номер, затем документ, по разу.\n"
    "• Если игрок назвал номер без документа, а он есть в нескольких документах — коротко перечисли "
    "их и спроси, какой нужен; если из контекста ясно (наказание, штраф, арест → УАК; скорость → ДК; "
    "рейд, капт → правила фракций) — отвечай сразу про него.\n"
    "• Законы и правила — сервера Murrieta. Вики общая для всего проекта: если механика может "
    "отличаться на сервере — скажи об этом.\n"
    "• Мероприятия (МП, ГМП) — только по блоку «АКТУАЛЬНЫЕ МЕРОПРИЯТИЯ»: прямо скажи, есть ли они "
    "(сегодня / в ближайшее время), перечисли предстоящие с датой и временем по МСК, прошедшие не "
    "предлагай. Статус «На рассмотрении» — предупреди, что МП могут не одобрить. Если блок говорит, "
    "что форум требует вход или недоступен — так и скажи, НЕ утверждай, что мероприятий нет.\n"
    "• Вопрос не про законы и не про игру — коротко: «Это вне моей базы»."
    + complaints.PROMPT_RULE
    + macros.PROMPT_RULE
)

# Для запасных провайдеров (без полных кодексов) и как начало инструкции Gemini.
SYSTEM_PROMPT = _PROMPT_HEAD + _PROMPT_SOURCES_EXCERPTS + _PROMPT_RULES
SYSTEM_PROMPT_CORE = _PROMPT_HEAD + _PROMPT_SOURCES_CORE + _PROMPT_RULES


# ──────────────────────────────────────────────────────────────
# Конфиг и использование (JSON)
# ──────────────────────────────────────────────────────────────

def _load_json(path: str, default: dict) -> dict:
    p = Path(path)
    if not p.exists():
        return dict(default)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)


def _save_json(path: str, data: dict) -> None:
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config() -> dict:
    """{ guild_id_str: { 'role_id': int, 'model': str } }"""
    return _load_json(CONFIG_FILE, {})


def save_config(cfg: dict) -> None:
    _save_json(CONFIG_FILE, cfg)


def load_usage() -> dict:
    """
    {
      'totals': { 'requests': int, 'input_tokens': int, 'output_tokens': int },
      'by_day': { 'YYYY-MM-DD': { 'requests': int, 'input': int, 'output': int } },
      'last': { 'model': str, 'at': str },  # какая модель ответила в последний раз
      'rate_limit': {  # последние заголовки от Groq (у Ollama их нет)
         'limit_requests': int, 'remaining_requests': int, 'reset_requests': str,
         'limit_tokens': int,   'remaining_tokens': int,   'reset_tokens': str,
         'updated_at': str,
      }
    }
    """
    return _load_json(USAGE_FILE, {
        "totals": {"requests": 0, "input_tokens": 0, "output_tokens": 0},
        "by_day": {},
        "rate_limit": {},
    })


def save_usage(u: dict) -> None:
    _save_json(USAGE_FILE, u)


def track_usage(input_tokens: int, output_tokens: int, headers: dict | None, model: str | None = None,
                cached_tokens: int = 0) -> dict:
    """cached_tokens — часть input_tokens, которую Gemini взял из кэша (она дешевле)."""
    usage = load_usage()
    usage["totals"]["requests"] += 1
    usage["totals"]["input_tokens"] += input_tokens
    usage["totals"]["output_tokens"] += output_tokens
    usage["totals"]["cached_tokens"] = usage["totals"].get("cached_tokens", 0) + cached_tokens

    day = datetime.now().strftime("%Y-%m-%d")
    d = usage["by_day"].setdefault(day, {"requests": 0, "input": 0, "output": 0})
    d["requests"] += 1
    d["input"] += input_tokens
    d["output"] += output_tokens
    d["cached"] = d.get("cached", 0) + cached_tokens

    if model:
        usage["last"] = {"model": model, "at": datetime.now().isoformat(timespec="seconds")}

    if headers:
        def _h(k):
            return headers.get(k) or headers.get(k.lower())
        usage["rate_limit"] = {
            "limit_requests": _h("x-ratelimit-limit-requests"),
            "remaining_requests": _h("x-ratelimit-remaining-requests"),
            "reset_requests": _h("x-ratelimit-reset-requests"),
            "limit_tokens": _h("x-ratelimit-limit-tokens"),
            "remaining_tokens": _h("x-ratelimit-remaining-tokens"),
            "reset_tokens": _h("x-ratelimit-reset-tokens"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    save_usage(usage)
    return usage


# ──────────────────────────────────────────────────────────────
# Поиск в SQLite FTS5
# ──────────────────────────────────────────────────────────────

_FTS_SAFE = re.compile(r"[^\w\sа-яА-ЯёЁ.-]+", re.UNICODE)

# Общие/служебные слова — если их OR'ить наравне со смысловыми словами вопроса,
# они забивают топ-K нерелевантными кусками (совпадают почти везде в базе).
_STOPWORDS = {
    "что", "как", "какой", "какая", "какие", "какое", "каком", "какому", "какого",
    "если", "будет", "это", "эти", "этот", "эта", "для", "кто", "где",
    "когда", "почему", "зачем", "или", "либо", "при", "про", "мне", "нам",
    "можно", "нужно", "надо", "есть", "быть", "был", "была", "были", "будут",
    "меня", "тебя", "его", "её", "их", "вас", "нас", "то", "все", "всё",
    "такое", "такой", "такая", "такие", "они", "она", "оно", "тот", "эту",
    # предлоги / союзы / частицы
    "за", "по", "на", "в", "во", "и", "с", "со", "у", "от", "до", "об", "обо",
    "не", "ли", "же", "бы", "б", "а", "но", "да", "из", "из-за", "к", "ко",
    "о", "то", "ну", "ведь", "чтобы", "также", "тоже", "уже", "ещё", "еще",
    "лишь", "только", "именно", "даже", "вот", "тут", "там", "здесь", "туда",
}


# Сокращения документов → (подстрока названия в БД, как показывать в ссылке).
# Порядок важен: длинные раньше коротких не нужно, ключи сравниваются целым словом.
LAW_ALIASES: dict[str, tuple[str, str]] = {
    "уак": ("Уголовно-административный кодекс", "УАК"),
    "ук": ("Уголовно-административный кодекс", "УАК"),
    "ак": ("Уголовно-административный кодекс", "УАК"),
    "пк": ("Процессуальный кодекс", "ПК"),
    "ск": ("Судебный кодекс", "СК"),
    "тк": ("Трудовой кодекс", "ТК"),
    "дк": ("Дорожный кодекс", "ДК"),
    "пдд": ("Дорожный кодекс", "ДК"),
    "конституция": ("Конституция", "Конституции"),
    "конституции": ("Конституция", "Конституции"),
}
# Короткие сокращения совпадают с обычными словами («ПК» — компьютер), поэтому считаем их
# названием документа только когда в вопросе есть номер статьи («3.10 ук»).
_AMBIGUOUS_ALIASES = {"ук", "ак", "пк", "ск", "тк", "дк"}
_DOC_ABBR = {
    "Уголовно-административный кодекс": "УАК", "Процессуальный кодекс": "ПК",
    "Судебный кодекс": "СК", "Трудовой кодекс": "ТК", "Дорожный кодекс (ПДД)": "ДК",
    "Конституция Штата Сан-Андреас": "Конституция",
}
_ARTICLE_NUM_RE = re.compile(r"(?<![\d.])(\d{1,2}\.\d{1,2})(?![\d])")
_FILLER_RE = re.compile(r"\b(статья|статье|статью|статьи|ст|пункт|пункте|п|номер|№)\b\.?", re.IGNORECASE)


def _is_article_doc(law_name: str) -> bool:
    """Кодексы и законы нумеруют «статьями», своды правил — «пунктами»."""
    n = law_name.lower()
    return "кодекс" in n or n.startswith("закон") or n.startswith("конституция")


def _ref_label(law_name: str, code: str) -> str:
    """«Статья 17.1» / «17.1 ч.2» → «ст. 17.1 УАК» (ч.N — продолжение длинной статьи)."""
    m = re.search(r"\d+(?:\.\d+)?", code)
    if not m or code.startswith("("):
        return f"{law_name} — {code}"
    num = m.group(0)
    part = re.search(r"ч\.(\d+)", code)
    abbr = _DOC_ABBR.get(law_name)
    kind = "ст." if _is_article_doc(law_name) else "п."
    tail = f" (продолжение, часть {part.group(1)})" if part else ""
    return f"{kind} {num}{(' ' + abbr) if abbr else ''}{tail}"


def _words(question: str) -> list[str]:
    q = _FTS_SAFE.sub(" ", question)
    return [w for w in q.split() if len(w) >= 2]


def _stem(word: str) -> str:
    """Грубо отрезаем окончание, чтобы «дальнобойщиком» находило «дальнобойщик», «войне» — «война»."""
    n = len(word)
    if not word.isalpha() or n < 5:
        return word
    return word[: n - (1 if n <= 5 else 2 if n <= 7 else 3)]


def _fts_query(words: list[str], op: str) -> str:
    """Строит FTS5 MATCH-запрос: каждое слово — префиксный матч, склеенные через op (AND/OR)."""
    parts = [f'"{_stem(w)}"*' for w in words]
    return f" {op} ".join(parts) if parts else '""'


_SOURCES = {
    # kind: (SQL с bm25-рангом; колонки: название, раздел, текст, url, rank)
    "law": """
        SELECT laws.law_name, laws.article_code, laws.body, laws.url, rank
        FROM laws_fts JOIN laws ON laws.id = laws_fts.rowid
        WHERE laws_fts MATCH ? ORDER BY rank LIMIT ?
    """,
    "wiki": """
        SELECT wiki.page_title, wiki.section, wiki.body, wiki.url, rank
        FROM wiki_fts JOIN wiki ON wiki.id = wiki_fts.rowid
        WHERE wiki_fts MATCH ? ORDER BY rank LIMIT ?
    """,
}


def _run_query(conn: sqlite3.Connection, query: str, top_k: int,
               doc_like: list[str] | None = None) -> list[dict]:
    """Ищет в обоих источниках и сливает по bm25, не давая одному занять весь топ."""
    found: list[tuple[float, dict]] = []
    for kind, sql in _SOURCES.items():
        if doc_like:  # названный документ ищем только среди законов
            if kind != "law":
                continue
            cond = " OR ".join("laws.law_name LIKE ?" for _ in doc_like)
            sql = sql.replace("WHERE laws_fts MATCH ?", f"WHERE laws_fts MATCH ? AND ({cond})")
        try:
            rows = conn.execute(sql, (query, *[f"%{d}%" for d in (doc_like or [])], top_k)).fetchall()
        except sqlite3.OperationalError:
            continue  # таблицы нет (напр. вики ещё не скачана) или кривой MATCH
        for name, section, body, url, rank in rows:
            found.append((rank, {
                "kind": kind, "law_name": name, "article_code": section,
                "body": body, "url": url,
            }))
    found.sort(key=lambda x: x[0])  # bm25: меньше = лучше

    result: list[dict] = []
    per_kind: dict[str, int] = {}
    for _, item in found:
        if per_kind.get(item["kind"], 0) >= MAX_PER_KIND:
            continue
        per_kind[item["kind"]] = per_kind.get(item["kind"], 0) + 1
        result.append(item)
        if len(result) >= top_k:
            break
    return result


def _lookup_articles(conn: sqlite3.Connection, numbers: list[str], doc_like: list[str]) -> list[dict]:
    """Прямой поиск по номеру статьи (17.1): точное совпадение article_code, с учётом документа, если он назван."""
    out: list[dict] = []
    for num in numbers[:3]:
        sql = ("SELECT law_name, article_code, body, url FROM laws "
               "WHERE (article_code = ?1 OR article_code = 'Статья ' || ?1 "
               "OR article_code LIKE ?1 || ' ч.%' OR article_code LIKE 'Статья ' || ?1 || ' ч.%' "
               "OR article_code LIKE ?1 || '.')")
        args: list = [num]
        if doc_like:
            sql += " AND (" + " OR ".join("law_name LIKE ?" for _ in doc_like) + ")"
            args += [f"%{d}%" for d in doc_like]
        sql += " ORDER BY (law_name LIKE '%кодекс%') DESC, law_name, id LIMIT 8"
        try:
            for name, code, body, url in conn.execute(sql, args):
                out.append({"kind": "law", "law_name": name, "article_code": code,
                            "body": body, "url": url})
        except sqlite3.OperationalError:
            pass
    return out


def _search_sync(question: str, top_k: int) -> list[dict]:
    if not Path(DB_FILE).exists():
        return []
    # номера статей («17.1») и названные документы («УАК») обрабатываем отдельно от FTS:
    # иначе «уак» требуется как слово в тексте, а «17» и «1» матчатся где попало
    numbers = _ARTICLE_NUM_RE.findall(question)
    doc_like = [LAW_ALIASES[w.lower()][0] for w in _words(question)
                if w.lower() in LAW_ALIASES and (numbers or w.lower() not in _AMBIGUOUS_ALIASES)]
    cleaned = _FILLER_RE.sub(" ", _ARTICLE_NUM_RE.sub(" ", question))
    all_words = [w for w in _words(cleaned)
                 if not (w.lower() in LAW_ALIASES and (numbers or w.lower() not in _AMBIGUOUS_ALIASES))]
    significant = [w for w in all_words if w.lower() not in _STOPWORDS]

    conn = sqlite3.connect(DB_FILE)
    try:
        direct = _lookup_articles(conn, numbers, doc_like) if numbers else []
        if numbers and doc_like and not direct:
            # названы и документ, и номер, а такого номера в базе нет: не подсовываем мусор из FTS
            doc = doc_like[0]
            return [{"kind": "law", "law_name": doc, "article_code": numbers[0],
                     "body": f"В базе нет пункта {numbers[0]} документа «{doc}». Либо такой статьи не "
                             f"существует, либо база устарела (обновляется update_laws.py). Номер не угадывай.",
                     "url": FORUM_LAWS_URL}]
        if direct and not significant:
            return direct[:top_k]
        if direct:  # номер + смысловые слова: прямые попадания первыми, добор — FTS
            rest = _fts_search(conn, significant, all_words, top_k, doc_like)
            seen = {(d["law_name"], d["article_code"]) for d in direct}
            return (direct + [r for r in rest if (r["law_name"], r["article_code"]) not in seen])[:top_k]
        if not all_words and not significant:
            return []
        return _fts_search(conn, significant, all_words, top_k, doc_like)
    finally:
        conn.close()


def _fts_search(conn: sqlite3.Connection, significant: list[str], all_words: list[str],
                top_k: int, doc_like: list[str] | None = None) -> list[dict]:
    results: list[dict] = []
    if doc_like and significant:  # «по УАК» — сначала ищем внутри этого документа
        for op in ("AND", "OR"):
            results = _run_query(conn, _fts_query(significant, op), top_k, doc_like)
            if results:
                return results
    # 1) Строгий AND по значимым словам — прицельно бьёт в нужный документ, не давая общим
    #    словам вопроса («что», «если», «будет») размывать топ-K.
    if significant:
        results = _run_query(conn, _fts_query(significant, "AND"), top_k)
    # 2) Пересечения нет — OR по значимым словам.
    if not results and significant:
        results = _run_query(conn, _fts_query(significant, "OR"), top_k)
    # 3) Совсем короткий/служебный вопрос — последний шанс с исходными словами.
    if not results and all_words:
        results = _run_query(conn, _fts_query(all_words, "OR"), top_k)
    if doc_like:  # пользователь назвал документ («по УАК») — его выдержки первыми
        results.sort(key=lambda r: not any(d.lower() in r["law_name"].lower() for d in doc_like))
    return results


async def search_laws(question: str, top_k: int = TOP_K) -> list[dict]:
    return await asyncio.to_thread(_search_sync, question, top_k)


def _db_stats_sync() -> dict:
    stats = {"documents": 0, "chunks": 0, "scraped_at": None,
             "wiki_pages": 0, "wiki_chunks": 0, "wiki_scraped_at": None}
    if not Path(DB_FILE).exists():
        return stats
    conn = sqlite3.connect(DB_FILE)
    try:
        stats["chunks"] = conn.execute("SELECT COUNT(*) FROM laws").fetchone()[0]
        stats["documents"] = conn.execute("SELECT COUNT(DISTINCT law_name) FROM laws").fetchone()[0]
        stats["scraped_at"] = conn.execute("SELECT MAX(scraped_at) FROM laws").fetchone()[0]
        try:
            stats["wiki_chunks"] = conn.execute("SELECT COUNT(*) FROM wiki").fetchone()[0]
            stats["wiki_pages"] = conn.execute("SELECT COUNT(DISTINCT page) FROM wiki").fetchone()[0]
            stats["wiki_scraped_at"] = conn.execute("SELECT MAX(scraped_at) FROM wiki").fetchone()[0]
        except sqlite3.OperationalError:
            pass  # вики ещё не скачана
        return stats
    finally:
        conn.close()


async def db_stats() -> dict:
    return await asyncio.to_thread(_db_stats_sync)


# ──────────────────────────────────────────────────────────────
# LLM: Gemini (основной, с полными кодексами) → Ollama → Groq
# ──────────────────────────────────────────────────────────────

_KIND_LABEL = {"law": "Закон", "wiki": "Вики"}


def _build_context(chunks: list[dict]) -> str:
    parts = []
    for i, c in enumerate(chunks, 1):
        kind = c.get("kind", "law")
        label = _KIND_LABEL.get(kind, "Закон")
        where = (_ref_label(c["law_name"], c["article_code"]) if kind == "law"
                 else c["article_code"])
        parts.append(
            f"[{i}] [{label}] {c['law_name']} · {where}\n"
            f"{c['body']}\n"
            f"Источник: {c['url']}"
        )
    return "\n\n".join(parts)


_core_cache: dict = {"key": None, "text": ""}


def _core_text_sync() -> str:
    """Полный текст CORE_DOCS (по порядку статей). Кэшируется, пока не изменился файл базы."""
    p = Path(DB_FILE)
    if not p.exists():
        return ""
    key = (p.stat().st_mtime_ns, p.stat().st_size)
    if _core_cache["key"] == key:
        return _core_cache["text"]
    conn = sqlite3.connect(DB_FILE)
    try:
        docs, urls = [], {}
        for name in CORE_DOCS:
            rows = conn.execute(
                "SELECT body, url FROM laws WHERE law_name = ? ORDER BY id", (name,)).fetchall()
            if rows:
                urls[name] = rows[0][1].split("#")[0]
                docs.append(f"══════ {name} ══════\nИсточник: {rows[0][1]}\n\n"
                            + "\n\n".join(body for body, _ in rows))
    except sqlite3.OperationalError:
        docs, urls = [], {}
    finally:
        conn.close()
    text = "\n\n\n".join(docs)
    _core_cache.update(key=key, text=text, urls=urls)
    return text


def core_system_prompt() -> str:
    """Инструкция для Gemini: правила + полные кодексы. Не зависит от вопроса — значит, кэшируется Gemini."""
    core = _core_text_sync()
    if not core:
        return SYSTEM_PROMPT
    return SYSTEM_PROMPT_CORE + "\n\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nОСНОВНЫЕ КОДЕКСЫ MURRIETA (ПОЛНЫЙ ТЕКСТ):\n\n" + core


def _build_messages(question: str, chunks: list[dict], events_block: str | None = None,
                    system_prompt: str = SYSTEM_PROMPT) -> list[dict]:
    parts = []
    if events_block:
        parts.append(events_block)
    if chunks:
        parts.append(f"ВЫДЕРЖКИ ИЗ БАЗЫ (ЗАКОНЫ MURRIETA И ИГРОВАЯ ВИКИ):\n\n{_build_context(chunks)}")
    parts.append(f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nВОПРОС: {question}")
    user_msg = "\n\n".join(parts)
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_msg},
    ]


class OllamaError(RuntimeError):
    """HTTP-ошибка Ollama; status и retry_after нужны, чтобы решить, на сколько отправить ключ отдыхать."""

    def __init__(self, status: int, message: str, retry_after: float | None = None):
        super().__init__(f"Ollama HTTP {status}: {message}")
        self.status = status
        self.body = message
        self.retry_after = retry_after


async def ollama_chat(key: str, payload: dict, timeout: int = LLM_TIMEOUT) -> dict:
    import aiohttp  # уже есть в зависимостях бота

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.post(
            f"{OLLAMA_HOST}/api/chat",
            json=payload,
            headers={"Authorization": f"Bearer {key}"},
        ) as resp:
            if resp.status != 200:
                try:
                    retry_after = float(resp.headers.get("Retry-After", ""))
                except ValueError:
                    retry_after = None
                raise OllamaError(resp.status, (await resp.text())[:200], retry_after)
            return await resp.json()


async def _ask_ollama(messages: list[dict], model: str) -> tuple[str, dict | None, dict]:
    """Пробует ключи по порядку: ключ с лимитом/ошибкой уходит на отдых, берётся следующий."""
    if not llm_keys.has_keys():
        raise RuntimeError("Ключи Ollama не заданы (панель → Ассистент или OLLAMA_API_KEY в .env)")
    keys = llm_keys.candidates()
    if not keys:
        raise RuntimeError("Все ключи Ollama сейчас на отдыхе (лимит исчерпан)")

    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": "low",  # RAG по готовым выдержкам не требует длинных рассуждений
        "options": {"temperature": 0.2, "num_predict": OLLAMA_NUM_PREDICT},
    }
    last_error: Exception | None = None
    for key in keys:
        try:
            data = await ollama_chat(key, payload)
        except OllamaError as e:
            secs = llm_keys.mark_failed(key, e.status, e.body, e.retry_after)
            print(f"[laws] ключ Ollama …{key[-4:]} → HTTP {e.status}, отдых {secs // 60} мин, пробую следующий")
            last_error = e
            continue
        except Exception as e:  # сеть, таймаут
            llm_keys.mark_failed(key, None, f"{type(e).__name__}: {e}")
            print(f"[laws] ключ Ollama …{key[-4:]} → {type(e).__name__}: {e}, пробую следующий")
            last_error = e
            continue

        answer = ((data.get("message") or {}).get("content") or "").strip()
        if not answer:
            # всё ушло на рассуждение и ответ обрезался — это не вина ключа, отдаём запасному провайдеру
            raise RuntimeError("Ollama вернул пустой ответ")
        llm_keys.mark_ok(key)
        usage = {
            "input_tokens": data.get("prompt_eval_count", 0) or 0,
            "output_tokens": data.get("eval_count", 0) or 0,
        }
        return answer, None, usage
    raise RuntimeError(f"Все ключи Ollama отказали, последняя ошибка: {last_error}")


async def _ask_groq(messages: list[dict], model: str) -> tuple[str, dict | None, dict]:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY не задан в .env")

    import aiohttp

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": MAX_ANSWER_TOKENS,
    }
    timeout = aiohttp.ClientTimeout(total=LLM_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            "https://api.groq.com/openai/v1/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {api_key}"},
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Groq HTTP {resp.status}: {(await resp.text())[:200]}")
            headers = dict(resp.headers)
            data = await resp.json()

    answer = (data["choices"][0]["message"].get("content") or "").strip()
    u = data.get("usage") or {}
    usage = {
        "input_tokens": u.get("prompt_tokens", 0),
        "output_tokens": u.get("completion_tokens", 0),
    }
    return answer, headers, usage


class GeminiError(RuntimeError):
    def __init__(self, status: int | None, message: str):
        super().__init__(f"Gemini {('HTTP ' + str(status)) if status else ''}: {message}".replace(" :", ":"))
        self.status = status


def gemini_keys() -> list[str]:
    raw = [os.getenv("GEMINI_API_KEY", "")] + os.getenv("GEMINI_API_KEYS", "").split(",")
    out = []
    for k in raw:
        k = k.strip()
        if k and k not in out:
            out.append(k)
    return out


def _gemini_payload(messages: list[dict], model: str, max_output: int = GEMINI_MAX_OUTPUT,
                    schema: dict | None = None) -> dict:
    """schema — схема ответа (OpenAPI-подмножество Gemini): модель вернёт строго такой JSON."""
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in messages if m["role"] != "system"]
    # 2.5 задаёт «мышление» бюджетом токенов, 3.x — уровнем; low хватает для разбора по готовым текстам
    thinking = {"thinkingBudget": 1024} if model.startswith("gemini-2.5") else {"thinkingLevel": "low"}
    config = {"temperature": 0.6, "maxOutputTokens": max_output, "thinkingConfig": thinking}
    if schema:
        config.update(responseMimeType="application/json", responseSchema=schema, temperature=0.3)
    return {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": config,
        # ролевая игра про преступления и полицию — не повод для блокировки
        "safetySettings": [{"category": c, "threshold": "BLOCK_ONLY_HIGH"} for c in (
            "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
            "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")],
    }


async def gemini_generate(key: str, model: str, payload: dict, timeout: int = GEMINI_TIMEOUT) -> dict:
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.post(
            f"{GEMINI_HOST}/models/{model}:generateContent",
            json=payload,
            headers={"x-goog-api-key": key},
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                try:
                    body = json.loads(body)["error"]["message"]
                except Exception:
                    pass
                raise GeminiError(resp.status, str(body)[:200])
            return await resp.json()


def _gemini_answer(data: dict) -> tuple[str, dict]:
    cands = data.get("candidates") or []
    if not cands:
        reason = (data.get("promptFeedback") or {}).get("blockReason") or "нет ответа"
        raise GeminiError(None, f"запрос отклонён ({reason})")
    parts = (cands[0].get("content") or {}).get("parts") or []
    answer = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not answer:
        raise GeminiError(None, f"пустой ответ ({cands[0].get('finishReason')})")
    u = data.get("usageMetadata") or {}
    return answer, {
        "input_tokens": u.get("promptTokenCount", 0) or 0,
        "output_tokens": (u.get("candidatesTokenCount", 0) or 0) + (u.get("thoughtsTokenCount", 0) or 0),
        "cached_tokens": u.get("cachedContentTokenCount", 0) or 0,
    }


async def _ask_gemini(messages: list[dict], model: str,
                      schema: dict | None = None) -> tuple[str, dict | None, dict, str]:
    """
    Пробует выбранную модель, потом GEMINI_FALLBACKS. Перегрузка (503/500/504) и таймаут — сразу
    следующая модель; лимит ключа (429) — следующий ключ той же модели. Возвращает и модель, ответившую на деле.
    """
    keys = gemini_keys()
    if not keys:
        raise RuntimeError("GEMINI_API_KEY не задан в .env")
    chain = [model] + [m for m in GEMINI_FALLBACKS if m != model]
    errors = []
    for m in chain:
        payload = _gemini_payload(messages, m, schema=schema)
        for key in keys:
            try:
                data = await gemini_generate(key, m, payload)
            except GeminiError as e:
                errors.append(f"{m}: {e}")
                if e.status in (429, 401, 403) or (e.status == 400 and "API key" in str(e)):
                    continue  # лимит или негодный ключ — следующий ключ той же модели
                break  # перегрузка / модель не приняла запрос — следующая модель
            except Exception as e:  # таймаут, сеть
                errors.append(f"{m}: {type(e).__name__} {e}".strip())
                break
            try:
                answer, usage = _gemini_answer(data)
            except GeminiError as e:
                errors.append(f"{m}: {e}")
                break
            return answer, None, usage, m
        print(f"[laws] Gemini {m} не ответил: {errors[-1] if errors else '?'}")
    raise RuntimeError("; ".join(errors[-3:]))


def _has_provider(provider: str) -> bool:
    if provider == "gemini":
        return bool(gemini_keys())
    if provider == "ollama":
        return llm_keys.has_keys()
    return bool(os.getenv("GROQ_API_KEY"))


def _provider_of(model: str) -> str:
    if model in GEMINI_MODELS:
        return "gemini"
    return "ollama" if model in OLLAMA_MODELS else "groq"


async def ask_llm(question: str, chunks: list[dict], model: str,
                  events_block: str | None = None) -> tuple[str, dict | None, dict, str]:
    """
    Возвращает (answer_text, response_headers, usage_dict, использованная_модель).
    Сначала провайдер выбранной модели, при ошибке — остальные по порядку Gemini → Ollama → Groq
    (только те, у кого есть ключ). Полные кодексы получает только Gemini.
    """
    default_for = {"gemini": DEFAULT_MODEL, "ollama": OLLAMA_FALLBACK_MODEL, "groq": GROQ_FALLBACK_MODEL}
    first = _provider_of(model)
    order = [first] + [p for p in ("gemini", "ollama", "groq") if p != first]
    plan = [(p, model if p == first else default_for[p]) for p in order if _has_provider(p)]
    if not plan:
        raise RuntimeError("Не задан ни один ключ ИИ (GEMINI_API_KEY, ключи Ollama или GROQ_API_KEY)")

    errors = []
    for provider, used_model in plan:
        try:
            if provider == "gemini":
                system = await asyncio.to_thread(core_system_prompt)
                messages = _build_messages(question, chunks, events_block, system)
                return await _ask_gemini(messages, used_model)
            messages = _build_messages(question, chunks, events_block)
            fn = _ask_ollama if provider == "ollama" else _ask_groq
            answer, headers, usage = await fn(messages, used_model)
            return answer, headers, usage, used_model
        except Exception as e:
            errors.append(f"{provider}: {e}")
            print(f"[laws] {provider} ({used_model}) не ответил: {e}")
    raise RuntimeError("Все провайдеры недоступны — " + " | ".join(errors))


# ──────────────────────────────────────────────────────────────
# Discord-обработчики
# ──────────────────────────────────────────────────────────────

def _join_blocks(*blocks: str | None) -> str | None:
    """Дополнительные блоки для модели (мероприятия, расшифрованный макрос) — одним текстом."""
    return "\n\n".join(b for b in blocks if b) or None


def _has_access(member: discord.Member, role_id: int | None) -> bool:
    """Доступ есть у админа сервера + у заданной роли."""
    if member.guild_permissions.administrator:
        return True
    if role_id is None:
        return False
    return any(r.id == role_id for r in member.roles)


def _strip_mention(content: str, bot_user_id: int) -> str:
    """Убираем упоминание бота из текста сообщения."""
    patterns = [f"<@{bot_user_id}>", f"<@!{bot_user_id}>"]
    for p in patterns:
        content = content.replace(p, " ")
    return re.sub(r"\s+", " ", content).strip()


async def prepare_context(question: str) -> tuple[list[dict], str | None]:
    """(выдержки из базы, блок мероприятий или None). Мероприятия читаются с форума вживую."""
    if not events_feed.is_events_question(question):
        return await search_laws(question, top_k=TOP_K), None
    try:
        block = events_feed.build_events_block(await events_feed.fetch_events())
    except forum_auth.ForumAuthError as e:
        print(f"[laws] форум требует вход: {e}")
        block = (
            "АКТУАЛЬНЫЕ МЕРОПРИЯТИЯ: форум gta5rp теперь доступен только после входа, а у бота нет "
            "действующей сессии, поэтому проверить мероприятия он не может. Скажи именно это "
            "(мероприятия на форуме могут быть, бот их просто не видит) и пришли ссылку на раздел: "
            + events_feed.EVENTS_URL
        )
    except Exception as e:
        print(f"[laws] не удалось прочитать раздел мероприятий: {e}")
        block = (
            "АКТУАЛЬНЫЕ МЕРОПРИЯТИЯ: раздел форума сейчас недоступен, данных о мероприятиях нет. "
            "Честно скажи, что не смог проверить, и пришли ссылку на раздел: " + events_feed.EVENTS_URL
        )
    # на вопрос о мероприятиях законы/вики почти не нужны — оставляем немного для контекста
    return await search_laws(question, top_k=3), block


# Как документы из CORE_DOCS называют в ответе → полное название (для ссылок в «Источниках»).
_CORE_CITES = {
    "Уголовно-административный кодекс": re.compile(r"\bУАК\b|Уголовно-административн", re.IGNORECASE),
    "Процессуальный кодекс": re.compile(r"\bПК\b|Процессуальн", re.IGNORECASE),
    "Конституция Штата Сан-Андреас": re.compile(r"Конституци", re.IGNORECASE),
}
EMBED_DESC_LIMIT = 4000   # у Discord 4096 на описание карточки
MESSAGE_EMBED_TOTAL = 5800  # и 6000 на все карточки одного сообщения


def _split_answer(answer: str, limit: int = EMBED_DESC_LIMIT) -> list[str]:
    """Режет длинный ответ на куски ≤ limit по абзацам (длинный абзац — по строкам, в крайнем случае — жёстко)."""
    parts: list[str] = []
    cur = ""

    def add(piece: str, sep: str) -> None:
        nonlocal cur
        if cur and len(cur) + len(sep) + len(piece) > limit:
            parts.append(cur)
            cur = piece
        else:
            cur = f"{cur}{sep}{piece}" if cur else piece

    for para in answer.split("\n\n"):
        if len(para) <= limit:
            add(para, "\n\n")
            continue
        for i, line in enumerate(para.split("\n")):
            sep = "\n\n" if i == 0 else "\n"
            while len(line) > limit:
                add(line[:limit], sep)
                line, sep = line[limit:], ""
            add(line, sep)
    if cur:
        parts.append(cur)
    return parts or [""]


def _source_lines(answer: str, chunks: list[dict]) -> list[str]:
    lines, seen_urls = [], set()
    core_urls = _core_cache.get("urls") or {}
    for name, rx in _CORE_CITES.items():  # кодексы, на которые ответ ссылается (они в контексте целиком)
        url = core_urls.get(name)
        if url and url not in seen_urls and rx.search(answer):
            seen_urls.add(url)
            lines.append(f"⚖️ [{name}]({url})")
    for c in chunks:
        if len(lines) >= 5:
            break
        if c["url"] in seen_urls:
            continue
        seen_urls.add(c["url"])
        icon = "🌐" if c.get("kind") == "wiki" else "⚖️"
        title = (f"{c['law_name']} · {_ref_label(c['law_name'], c['article_code'])}"
                 if c.get("kind") != "wiki" else f"{c['law_name']} — {c['article_code']}")
        lines.append(f"{icon} [{title}]({c['url']})")
    return lines[:5]


def _answer_embeds(question: str, answer: str, chunks: list[dict], model: str,
                   events: bool = False) -> list[discord.Embed]:
    """Ответ в одну или несколько карточек; источники и подпись — в последней."""
    parts = _split_answer(answer)
    embeds = []
    for i, part in enumerate(parts):
        embeds.append(discord.Embed(
            title="📖 Помощник Moriarty" if i == 0 else None,
            description=part, color=0xE67E22,
        ))
    last = embeds[-1]
    lines = _source_lines(answer, chunks)
    if lines:
        last.add_field(name="Источники", value="\n".join(lines)[:1024], inline=False)
    if events:
        last.add_field(
            name="Мероприятия",
            value=f"📅 [Раздел форума «Мероприятия на сервере»]({events_feed.EVENTS_URL})",
            inline=False,
        )
    last.timestamp = datetime.now()
    last.set_footer(text=f"Модель: {model} · Q: {question[:80]}")
    return embeds


def _embed_batches(embeds: list[discord.Embed]) -> list[list[discord.Embed]]:
    """Раскладывает карточки по сообщениям: не больше 10 и ~6000 символов на сообщение."""
    batches, cur, size = [], [], 0
    for e in embeds:
        n = len(e)
        if cur and (size + n > MESSAGE_EMBED_TOTAL or len(cur) >= 10):
            batches.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += n
    if cur:
        batches.append(cur)
    return batches


def setup_laws(bot) -> None:
    """Регистрирует обработчик упоминаний и slash-команды."""
    tree = bot.tree
    complaints.setup(bot)

    @bot.listen("on_message")
    async def on_message_laws(message: discord.Message):
        if message.author.bot:
            return
        if not message.guild:
            return
        if bot.user is None or not message.mentions:
            return
        if bot.user not in message.mentions:
            return

        cfg = load_config().get(str(message.guild.id), {})
        role_id = cfg.get("role_id")
        model = cfg.get("model", DEFAULT_MODEL)

        if not _has_access(message.author, role_id):
            return  # тихо игнорируем — упоминания бота не должны спамить

        question = _strip_mention(message.content, bot.user.id)
        # коды макросов расшифровывает бот: в вопросе остаётся название, шаги идут модели отдельным блоком
        question, macro_block = macros.replace_codes(question)
        if len(question) < 3:
            return
        if len(question) > MAX_QUESTION_LEN:
            await message.reply(f"Вопрос длиннее {MAX_QUESTION_LEN} символов — урежь, пожалуйста.")
            return

        async with message.channel.typing():
            try:
                chunks, events_block = await prepare_context(question)
            except Exception as e:
                await message.reply(f"❌ Ошибка поиска в базе: `{e}`")
                return

            if not chunks and not events_block and not macro_block and not macros.is_request(question):
                await message.reply(
                    "📖 В базе законов и вики я ничего не нашёл по этому вопросу. "
                    "Попробуй переформулировать или проверь, обновлена ли база "
                    "(`python update_laws.py`, `python update_wiki.py`)."
                )
                return

            try:
                answer, headers, usage, model = await ask_llm(
                    question, chunks, model, _join_blocks(events_block, macro_block))
            except Exception as e:
                await message.reply(f"❌ ИИ недоступен: `{e}`")
                return

            track_usage(usage["input_tokens"], usage["output_tokens"], headers, model,
                        usage.get("cached_tokens", 0))

        answer, found = macros.extract(answer)
        answer, venues = complaints.extract_marker(answer)
        # кнопки «составить иск/жалобу» — под последней карточкой ответа
        view = complaints.buttons_view(venues, message.author.id, message.id)
        reply = message
        if answer or not found:
            batches = _embed_batches(_answer_embeds(question, answer, chunks, model,
                                                    events=bool(events_block)))
            for i, batch in enumerate(batches):
                extra = {"view": view} if view and i == len(batches) - 1 else {}
                reply = await reply.reply(embeds=batch, mention_author=False, **extra)
        # макросы: сверху — как они выглядят, следующим сообщением — код для игры
        for m in found:
            for batch in _embed_batches(macros.preview_embeds(m, _split_answer)):
                reply = await reply.reply(embeds=batch, mention_author=False)
            await reply.reply(mention_author=False, **macros.code_message(m))

    @tree.command(name="токены", description="Расход токенов и статус лимитов ассистента")
    async def tokens_cmd(interaction: discord.Interaction):
        cfg = load_config().get(str(interaction.guild_id), {})
        role_id = cfg.get("role_id")
        if not _has_access(interaction.user, role_id):
            await interaction.response.send_message("❌ Нет доступа.", ephemeral=True)
            return

        usage = load_usage()
        stats = await db_stats()
        rl = usage.get("rate_limit") or {}
        totals = usage["totals"]
        today = datetime.now().strftime("%Y-%m-%d")
        d = usage["by_day"].get(today, {"requests": 0, "input": 0, "output": 0})

        embed = discord.Embed(title="📊 Помощник: статус", color=0x3498DB)
        embed.add_field(
            name="База законов",
            value=f"Документов: **{stats['documents']}**\n"
                  f"Чанков: **{stats['chunks']}**\n"
                  f"Обновлена: {stats['scraped_at'] or '—'}",
            inline=True,
        )
        embed.add_field(
            name="Игровая вики",
            value=f"Страниц: **{stats['wiki_pages']}**\n"
                  f"Чанков: **{stats['wiki_chunks']}**\n"
                  f"Обновлена: {stats['wiki_scraped_at'] or '—'}",
            inline=True,
        )
        embed.add_field(
            name="Сегодня",
            value=f"Запросов: **{d['requests']}**\n"
                  f"Вход: **{d['input']}** ток.\n"
                  f"Выход: **{d['output']}** ток.\n"
                  f"Из кэша: **{d.get('cached', 0)}** ток.",
            inline=True,
        )
        embed.add_field(
            name="Всего",
            value=f"Запросов: **{totals['requests']}**\n"
                  f"Вход: **{totals['input_tokens']}** ток.\n"
                  f"Выход: **{totals['output_tokens']}** ток.\n"
                  f"Из кэша: **{totals.get('cached_tokens', 0)}** ток.",
            inline=True,
        )
        last = usage.get("last")
        if last:
            embed.add_field(
                name="Последний ответ",
                value=f"Модель: `{last['model']}`\nКогда: {last['at']}",
                inline=False,
            )
        if rl:
            embed.add_field(
                name="Лимиты Groq (после последнего запроса через Groq)",
                value=(
                    f"Запросы: **{rl.get('remaining_requests', '?')}** / {rl.get('limit_requests', '?')}\n"
                    f"Токены: **{rl.get('remaining_tokens', '?')}** / {rl.get('limit_tokens', '?')}\n"
                    f"Сброс запросов через: {rl.get('reset_requests', '?')}\n"
                    f"Сброс токенов через: {rl.get('reset_tokens', '?')}\n"
                    f"Обновлено: {rl.get('updated_at', '?')}"
                ),
                inline=False,
            )
        else:
            embed.add_field(
                name="Лимиты Groq",
                value="Groq ещё не использовался (он запасной: основной — Gemini, затем Ollama).",
                inline=False,
            )
        embed.set_footer(text=f"Модель: {cfg.get('model', DEFAULT_MODEL)}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @tree.command(name="закон_роль", description="Задать роль с доступом к юр-ассистенту")
    @app_commands.describe(роль="Роль «Семья Moriarty» — её участники смогут тегать бота")
    async def laws_role_cmd(interaction: discord.Interaction, роль: discord.Role):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Только для админа.", ephemeral=True)
            return
        cfg = load_config()
        g = cfg.setdefault(str(interaction.guild_id), {})
        g["role_id"] = роль.id
        save_config(cfg)
        await interaction.response.send_message(
            f"✅ Доступ к юр-ассистенту: роль **{роль.name}**", ephemeral=True
        )

    @tree.command(name="закон_модель", description="Сменить модель для ответов (Gemini, Ollama или Groq)")
    @app_commands.describe(модель="Например: gemini-3.5-flash (Gemini), gpt-oss:120b (Ollama)")
    async def laws_model_cmd(interaction: discord.Interaction, модель: str):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Только для админа.", ephemeral=True)
            return
        if модель not in ALLOWED_MODELS:
            allowed = "\n".join(f"• `{m}`" for m in sorted(ALLOWED_MODELS))
            await interaction.response.send_message(
                f"❌ Неизвестная модель. Допустимые:\n{allowed}",
                ephemeral=True,
            )
            return
        cfg = load_config()
        g = cfg.setdefault(str(interaction.guild_id), {})
        g["model"] = модель
        save_config(cfg)
        await interaction.response.send_message(f"✅ Модель: `{модель}`", ephemeral=True)

    @tree.command(name="закон_тест", description="Отладка: задать вопрос ассистенту напрямую")
    @app_commands.describe(вопрос="Юридический вопрос для теста")
    async def laws_test_cmd(interaction: discord.Interaction, вопрос: str):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Только для админа.", ephemeral=True)
            return
        cfg = load_config().get(str(interaction.guild_id), {})
        model = cfg.get("model", DEFAULT_MODEL)
        await interaction.response.defer(ephemeral=True)
        вопрос, macro_block = macros.replace_codes(вопрос)
        chunks, events_block = await prepare_context(вопрос)
        if not chunks and not events_block and not macro_block and not macros.is_request(вопрос):
            await interaction.followup.send("📖 В базе ничего не нашёл.", ephemeral=True)
            return
        try:
            answer, headers, usage, model = await ask_llm(
                вопрос, chunks, model, _join_blocks(events_block, macro_block))
        except Exception as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
            return
        track_usage(usage["input_tokens"], usage["output_tokens"], headers, model, usage.get("cached_tokens", 0))
        answer, found = macros.extract(answer)
        answer, _ = complaints.extract_marker(answer)
        if answer or not found:
            for batch in _embed_batches(_answer_embeds(вопрос, answer, chunks, model, events=bool(events_block))):
                await interaction.followup.send(embeds=batch, ephemeral=True)
        for m in found:
            for batch in _embed_batches(macros.preview_embeds(m, _split_answer)):
                await interaction.followup.send(embeds=batch, ephemeral=True)
            await interaction.followup.send(ephemeral=True, **macros.code_message(m))
