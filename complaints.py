"""
complaints.py — помощник ассистента: составить иск или жалобу по описанной ситуации.

Как это выглядит для игрока:
  1. Игрок тегает бота с описанием ситуации. Если в ней есть на что жаловаться, модель ставит в конце
     ответа служебную строку [[ЖАЛОБА: суд, прокуратура, админ]] (laws_module её вырезает), и под ответом
     появляются кнопки — только для подходящих вариантов, первым — лучший.
  2. Кнопка открывает форму Discord из 5 полей; описание уже заполнено тем, что игрок написал боту.
  3. Gemini заполняет официальный шаблон форума (BB-код) и проверяет, всего ли хватает, чтобы иск/обращение
     приняли. Не хватает важного — игрок видит вопросы (скрыто от других) и кнопки «Дополнить» /
     «Опубликовать как есть». «Дополнить» открывает вторую форму с этими вопросами.
  4. Готовый документ бот публикует в том же канале ответом на вопрос игрока: карточка (что подаём,
     какие статьи, что сделать перед подачей, куда) + файл с BB-кодом для вставки на форум.

Данные игрока нигде не хранятся: всё, что нужно кнопке, зашито в её custom_id (вид подачи, автор,
сообщение с вопросом), поэтому кнопки работают и после перезапуска бота (DynamicItem).
Шаблоны взяты с форума Murrieta 2026-12-11 (ссылки в VENUES[...]["form_url"]).
"""

from __future__ import annotations

import io
import json
import re
from datetime import datetime, timedelta, timezone

import discord

MSK = timezone(timedelta(hours=3))
MARKER_RE = re.compile(r"[ \t]*`?\[\[\s*ЖАЛОБА\s*:\s*([^\]]*)\]\]`?[ \t]*", re.IGNORECASE)
MAX_QUESTIONS = 4

_TEMPLATE_COURT = """[RIGHT]В Федеральный суд штата Сан-Андреас
Юридическое представительство:[COLOR=rgb(251, 160, 38)][да/нет][/COLOR][/RIGHT]

[B]Данные истца:[/B]
Имя Фамилия:
Номер паспорта (ID-card):
Номер телефона:
Электронная почта:

[B]Данные ответчика:[/B]
Имя фамилия:
Место работы:
Должность:
Идентификационный знак:

[CENTER][B]ИСКОВОЕ ЗАЯВЛЕНИЕ[/B][/CENTER]

[COLOR=rgb(251, 160, 38)][Подробно опишите ситуацию c указанием даты и времени произошедшего, укажите в чем заключаются нарушения, как были затронуты ваши права.][/COLOR]

[CENTER][B]МАТЕРИАЛЫ ЗАЯВЛЕНИЯ[/B][/CENTER]

1. Копия паспорта истца: [COLOR=rgb(251, 160, 38)][*Гиперссылка*][/COLOR]
2. Доказательства: [COLOR=rgb(251, 160, 38)][*Гиперссылка*][/COLOR] / Истребовать у ответчика
3. Иные материалы: [COLOR=rgb(251, 160, 38)][*Гиперссылка*][/COLOR]

[CENTER][B]ПРОСЬБА К ФЕДЕРАЛЬНОМУ СУДУ[/B][/CENTER]

На основании вышеизложенного, прошу суд:
1. [Пример: Признать ответчика виновным в совершении преступлений, предусмотренных статьями (номера статей).]
2. [Пример: Аннулировать запись о судимости по статьям (номера статей) за (дата судимости).]
3. [Пример: Взыскать с ответчика моральную компенсацию за причинённые неудобства и моральный вред в размере $(сумма) в пользу истца.]

[RIGHT]Дата подачи искового заявления:
Подпись истца или его представителя:[/RIGHT]"""

_TEMPLATE_PROSECUTOR = """[RIGHT][SIZE=6][FONT=times new roman][U]В прокуратуру штата Сан-Андреас[/U][/FONT][/SIZE][SIZE=5]
От Гражданина Штата Сан-Андреас
[FONT=times new roman]Имя Фамилия: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][ИМЯ ФАМИЛИЯ][/FONT][/COLOR]
[FONT=times new roman]Номер паспорта: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][ID ПАСПОРТА][/FONT][/COLOR]
[FONT=times new roman]Номер телефона: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][НОМЕР ТЕЛЕФОНА][/FONT][/COLOR]
[FONT=times new roman]Электронная почта: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][((discord))@sa.com][/FONT][/COLOR][/SIZE]

[B][SIZE=5]Данные проверяемого лица:[/SIZE][/B]
[SIZE=5][FONT=times new roman]Имя Фамилия:[/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][ИМЯ ФАМИЛИЯ][/FONT][/COLOR]
[FONT=times new roman]Место работы:[/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][ФРАКЦИЯ, ПОДРАЗДЕЛЕНИЕ][/FONT][/COLOR]
[FONT=times new roman]Должность:[/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][ДОЛЖНОСТЬ][/FONT][/COLOR]
[FONT=times new roman]Идентификационный знак:[/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][ЖЕТОН/НАШИВКА/БЕЙДЖ][/FONT][/COLOR][/SIZE][/RIGHT]

[CENTER][B][SIZE=5]ОБРАЩЕНИЕ В ПРОКУРАТУРУ[/SIZE][/B][/CENTER]

[SIZE=5][COLOR=rgb(26, 188, 156)][FONT=times new roman]Опишите ситуацию с указанием даты и времени происшествия, конкретные действия или бездействие лица, которые, по вашему мнению, нарушают закон или права.[/FONT][/COLOR][/SIZE]

[CENTER][B][SIZE=5]ПРИЛОЖЕНИЯ К ОБРАЩЕНИЮ[/SIZE][/B][/CENTER]

[SIZE=5][FONT=times new roman]1. Копия паспорта заявителя: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][*КСЕРОКОПИЯ ПАСПОРТА*][/FONT][/COLOR]
[FONT=times new roman]2. Доказательства: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][*ССЫЛКА*][/FONT][/COLOR]
[FONT=times new roman]3. Иные материалы: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman][*ССЫЛКА*][/FONT][/COLOR][/SIZE]

[CENTER][B][SIZE=5]ПРОШЕНИЯ К ПРОКУРАТУРЕ[/SIZE][/B][/CENTER]

[SIZE=5][FONT=times new roman]На основании изложенного прошу органы прокуратуры:
1. Провести всестороннюю проверку изложенных фактов
2. Рассмотреть обращение для выявления со стороны сотрудника указанных в заявлении нарушений
3. Принять меры прокурорского реагирования, если будут выявлены дополнительные нарушения[/FONT][/SIZE]

[RIGHT][SIZE=5][FONT=times new roman]Дата подачи обращения: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman]ДЕНЬ.МЕСЯЦ.ГОД[/FONT][/COLOR]
[FONT=times new roman]Подпись заявителя: [/FONT][COLOR=rgb(26, 188, 156)][FONT=times new roman]ПОДПИСЬ[/FONT][/COLOR][/SIZE][/RIGHT]"""

_TEMPLATE_ADMIN = """Ваш игровой ник:
Ник нарушителя (и его ID, если известен):
Дата и время (МСК):
Нарушенный пункт правил:
Описание ситуации:
Доказательства (видео/скриншоты):"""

VENUES: dict[str, dict] = {
    "sud": {
        "marker": "суд", "emoji": "⚖️", "button": "Иск в суд", "title": "Исковое заявление в Федеральный суд",
        "modal_title": "Иск в Федеральный суд",
        "where": "Форум Murrieta → Government → Судебная власть → Федеральный суд. Тема: «Исковое заявление №…» "
                 "(номер — следующий после последнего в разделе).",
        "topic": "Исковое заявление №…",
        "forum_url": "https://forum.gta5rp.com/forums/federal-nyi-sud.1745/",
        "form_url": "https://forum.gta5rp.com/threads/forma-podachi-iskovykh-zayavlenii-v-federal-nyi-sud.3250049/",
        "deadline": "Иск не примут, если с события прошло больше 90 часов (Правила подачи исковых заявлений, "
                    "гл. IV ст. 1 «а»). После подачи иск нельзя редактировать без ходатайства.",
        "email": "Discord игрока",
        "template": _TEMPLATE_COURT, "bbcode": True, "filename": "iskovoe-zayavlenie.txt",
        "accused_label": "Ответчик: имя, где служит, должность, жетон",
    },
    "prok": {
        "marker": "прокуратура", "emoji": "📨", "button": "Жалоба в прокуратуру",
        "title": "Обращение в прокуратуру штата", "modal_title": "Обращение в прокуратуру",
        "where": "Форум Murrieta → Government → Министерство Юстиции → Жалобы в прокуратуру. Тема: «ОБРАЩЕНИЕ В "
                 "ПРОКУРАТУРУ ШТАТА САН-АНДРЕАС № … ОТ ГР-НА ИМЯ ФАМИЛИЯ».",
        "topic": "ОБРАЩЕНИЕ В ПРОКУРАТУРУ ШТАТА САН-АНДРЕАС № … ОТ ГР-НА ИМЯ ФАМИЛИЯ",
        "forum_url": "https://forum.gta5rp.com/forums/zhaloby-v-prokuraturu.1764/",
        "form_url": "https://forum.gta5rp.com/threads/myu-sistema-obrashchenii-i-khodataistv-v-prokuraturu-shtata-"
                    "san-andreas.3406039/",
        "deadline": "Прокуратура принимает, отклоняет или оставляет обращение без движения в течение 48 часов. "
                    "Обжаловать действия сотрудника можно в течение 120 часов (ст. 6 гл. VIII ПК). "
                    "Обращение нумеруется; после подачи — не редактировать без ходатайства.",
        "email": "Discord игрока в виде ((discord))@sa.com",
        "template": _TEMPLATE_PROSECUTOR, "bbcode": True, "filename": "obrashchenie-v-prokuraturu.txt",
        "accused_label": "Сотрудник: имя, где служит, должность, жетон",
    },
    "admin": {
        "marker": "админ", "emoji": "🛡️", "button": "Жалоба администрации", "title": "Жалоба администрации проекта",
        "modal_title": "Жалоба администрации",
        "where": "Жалобы на игроков, лидеров, администрацию и обжалования теперь подаются на сайте: "
                 "https://gta5rp.com/user/report (вход через аккаунт проекта), сервер — Murrieta.",
        "topic": "Жалоба на игрока НИК_НАРУШИТЕЛЯ",
        "forum_url": "https://gta5rp.com/user/report",
        "form_url": "https://forum.gta5rp.com/threads/zhaloby-na-igrokov.3237152/",
        "deadline": "Без видеозаписи (отката) жалобу почти наверняка отклонят — приложи её обязательно.",
        "email": "",
        "template": _TEMPLATE_ADMIN, "bbcode": False, "filename": "zhaloba-administracii.txt",
        "accused_label": "Нарушитель: ник и ID (если знаешь)",
    },
}
_BY_MARKER = {v["marker"]: k for k, v in VENUES.items()}

# Добавляется в инструкцию ассистента: так модель ставит служебную строку, по которой бот показывает кнопки.
PROMPT_RULE = (
    "\n• ЖАЛОБЫ: если игрок описал СВОЮ ситуацию и в ней есть нарушение против него, на которое можно "
    "пожаловаться, — добавь самой последней строкой ответа ровно `[[ЖАЛОБА: варианты]]`, варианты через "
    "запятую, первым — лучший: «суд» (иск в Федеральный суд: нарушены права игрока сотрудником гос. "
    "структуры, нужна компенсация, снятие судимости, наказание), «прокуратура» (проверка и расследование "
    "действий сотрудника), «админ» (нарушение правил проекта игроком или лидером — ДМ, NonRP и т.п.). "
    "Бот сам покажет по этой строке кнопки «составить иск/жалобу» — упомяни в ответе, что их можно "
    "нажать. Если жаловаться не на что или это вопрос не про ситуацию игрока — строку НЕ добавляй."
)


def extract_marker(answer: str) -> tuple[str, list[str]]:
    """Вырезает из ответа служебную строку [[ЖАЛОБА: …]] → (чистый ответ, ключи VENUES по порядку)."""
    venues: list[str] = []
    for m in MARKER_RE.finditer(answer):
        for word in re.split(r"[,;/]+", m.group(1)):
            key = _BY_MARKER.get(word.strip().lower())
            if key and key not in venues:
                venues.append(key)
    clean = re.sub(r"[ \t]+(?=\n|$)", "", MARKER_RE.sub(" ", answer))
    clean = re.sub(r"\n{3,}", "\n\n", re.sub(r"(?<=\S) {2,}(?=\S)", " ", clean)).strip()
    return clean, venues


# ──────────────────────────────────────────────────────────────
# Gemini: заполнить шаблон и проверить, всего ли хватает
# ──────────────────────────────────────────────────────────────

DRAFT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "document": {"type": "STRING"},
        "topic_title": {"type": "STRING"},
        "summary": {"type": "STRING"},
        "articles": {"type": "ARRAY", "items": {"type": "STRING"}},
        "checklist": {"type": "ARRAY", "items": {"type": "STRING"}},
        "questions": {"type": "ARRAY", "items": {
            "type": "OBJECT",
            "properties": {"label": {"type": "STRING"}, "hint": {"type": "STRING"}},
            "required": ["label", "hint"],
        }},
    },
    "required": ["document", "topic_title", "summary", "articles", "checklist", "questions"],
}


def _draft_instruction(venue: str, allow_questions: bool, discord_name: str, now: datetime) -> str:
    v = VENUES[venue]
    fmt = ("BB-код форума: сохрани ВСЕ теги и порядок шаблона, меняй только заполнители и пояснения в "
           "квадратных скобках" if v["bbcode"] else "обычный текст по полям шаблона")
    q_rule = (
        f"• questions — только если без ответа документ отклонят или он теряет смысл: не известен "
        f"ответчик/нарушитель (хоть что-то: имя, жетон, ведомство), нет даты и времени, нет данных "
        f"заявителя, непонятно, что произошло. Не больше {MAX_QUESTIONS}. label — короткий вопрос до 40 "
        f"символов, hint — подсказка до 100 символов. Ссылки на паспорт и видео не спрашивай: их игрок "
        f"прикрепит сам. Если всего хватает — пустой список."
        if allow_questions else
        "• questions — пустой список: игрок уже ответил на уточнения, составляй из того, что есть."
    )
    return (
        f"Ты — юрист семьи Moriarty на сервере Murrieta (GTA5RP). Составь для игрока документ: {v['title']}.\n"
        f"Сейчас {now:%d.%m.%Y %H:%M} по МСК. Discord игрока: {discord_name}.\n\n"
        "ПРАВИЛА:\n"
        f"• document — заполненный шаблон ниже, {fmt}. Пиши в деловом официальном стиле, от первого лица "
        "заявителя, без эмоций, жаргона и оскорблений.\n"
        "• Цветом ([COLOR=…]) в шаблоне выделены только заполнители: заполненное значение пиши БЕЗ "
        "цветового тега, а незаполненный заполнитель оставь вместе с его цветом.\n"
        "• Описание ситуации: последовательно дата и время, место, что сделал сотрудник/нарушитель, какие "
        "нормы этим нарушены — со ссылками на статьи из текстов законов (ст. 15.1 УАК, ст. 3 гл. V ПК…). "
        "Ссылайся только на статьи, которые есть в текстах и реально подходят.\n"
        "• НИЧЕГО не выдумывай: имён, номеров паспортов, телефонов, жетонов, ссылок, сумм, дат. Чего нет в "
        "данных игрока — оставь заполнителем как в шаблоне (например [*Гиперссылка*], $(сумма)), игрок "
        "допишет сам. Ссылки на доказательства, которые игрок дал, вставь в приложения; если видео нет — "
        "для суда пиши «Истребовать у ответчика».\n"
        f"• Электронная почта: {v['email'] or 'не нужна'}. Дата подачи — сегодняшняя. Подпись — имя и "
        "фамилия заявителя. Номер документа не проставляй — оставь «№…».\n"
        "• Просьбы: конкретные, разумные и по желанию игрока; если он ничего не написал — по смыслу ситуации.\n"
        f"• topic_title — строго по образцу «{v['topic']}»: ИМЯ ФАМИЛИЯ / НИК замени данными, «№ …» оставь "
        "как есть (номер игрок проставит сам).\n"
        "• summary — 2–4 предложения игроку на «ты»: что подаём, почему именно сюда, есть ли шансы.\n"
        "• articles — нарушенные нормы, каждая «ст. X документа — суть в 3–6 словах».\n"
        "• checklist — 2–6 коротких пунктов, что сделать перед подачей (скрин паспорта, видео, номер, срок).\n"
        f"{q_rule}\n\n"
        f"СРОКИ И ПОРЯДОК: {v['deadline']} Если по дате события срок уже прошёл или вот-вот пройдёт — "
        "обязательно скажи об этом в summary.\n\n"
        f"ШАБЛОН (официальная форма с форума Murrieta):\n{v['template']}"
    )


def _player_block(fields: dict, extra: list[tuple[str, str]] | None = None) -> str:
    lines = [f"{k}: {val.strip() or '—'}" for k, val in fields.items()]
    for q, a in extra or []:
        lines.append(f"Уточнение «{q}»: {a.strip() or '—'}")
    return "ДАННЫЕ ОТ ИГРОКА:\n" + "\n".join(lines)


async def draft(venue: str, fields: dict, discord_name: str, extra: list[tuple[str, str]] | None = None,
                allow_questions: bool = True) -> tuple[dict, str]:
    """Возвращает (черновик по DRAFT_SCHEMA, модель). Кодексы и найденные выдержки — как у ассистента."""
    import laws_module as L

    situation = fields.get("Что произошло", "")
    chunks = await L.search_laws(situation[:600] or VENUES[venue]["title"], top_k=8)
    core = L._core_text_sync()
    system = _draft_instruction(venue, allow_questions, discord_name, datetime.now(MSK))
    if core:
        system += "\n\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nОСНОВНЫЕ КОДЕКСЫ MURRIETA (ПОЛНЫЙ ТЕКСТ):\n\n" + core
    user = _player_block(fields, extra)
    if chunks:
        user = f"ВЫДЕРЖКИ ИЗ ДРУГИХ ЗАКОНОВ И ПРАВИЛ:\n\n{L._build_context(chunks)}\n\n━━━━━━━━━━━━━━━━\n{user}"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    text, _, usage, model = await L._ask_gemini(messages, L.DEFAULT_MODEL, schema=DRAFT_SCHEMA)
    L.track_usage(usage["input_tokens"], usage["output_tokens"], None, model, usage.get("cached_tokens", 0))
    data = json.loads(text)
    if not allow_questions:
        data["questions"] = []
    data["questions"] = [q for q in data.get("questions") or [] if q.get("label")][:MAX_QUESTIONS]
    return data, model


# ──────────────────────────────────────────────────────────────
# Публикация
# ──────────────────────────────────────────────────────────────

def result_embed(venue: str, data: dict, author: discord.abc.User, model: str) -> discord.Embed:
    v = VENUES[venue]
    e = discord.Embed(title=f"{v['emoji']} {v['title']} — готово", description=data.get("summary", "")[:3000],
                      color=0x2ECC71)
    e.add_field(name="Для кого", value=author.mention, inline=False)
    if data.get("articles"):
        e.add_field(name="Что нарушено", value="\n".join(f"• {a}" for a in data["articles"][:8])[:1024],
                    inline=False)
    if data.get("checklist"):
        e.add_field(name="Перед подачей", value="\n".join(f"☐ {c}" for c in data["checklist"][:8])[:1024],
                    inline=False)
    e.add_field(name="Куда подавать", value=f"{v['where']}\n{v['forum_url']}"[:1024], inline=False)
    if data.get("topic_title"):
        e.add_field(name="Название темы", value=f"`{data['topic_title'][:200]}`", inline=False)
    e.add_field(name="Сроки", value=v["deadline"][:1024], inline=False)
    how = ("Открой файл ниже, скопируй всё и вставь в новую тему (в редакторе форума — режим BB-кода `[ ]`)."
           if v["bbcode"] else "Открой файл ниже и перенеси ответы в форму на сайте.")
    e.add_field(name="Текст", value=how + " Строки в [квадратных скобках] замени своими данными.", inline=False)
    e.set_footer(text=f"Модель: {model} · проверь текст перед подачей — бот мог ошибиться")
    return e


async def publish(interaction: discord.Interaction, venue: str, data: dict, question_msg_id: int,
                  model: str) -> None:
    """Публикует готовый документ в канале — ответом на вопрос игрока (если он ещё есть)."""
    v = VENUES[venue]
    file = discord.File(io.BytesIO(data["document"].encode("utf-8")), filename=v["filename"])
    embed = result_embed(venue, data, interaction.user, model)
    channel = interaction.channel
    try:
        original = await channel.fetch_message(question_msg_id)
        await original.reply(embed=embed, file=file, mention_author=False)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
        await channel.send(embed=embed, file=file)


# ──────────────────────────────────────────────────────────────
# Discord: кнопка → форма → (уточнения) → публикация
# ──────────────────────────────────────────────────────────────

async def _question_text(channel, msg_id: int, bot_user_id: int) -> str:
    try:
        msg = await channel.fetch_message(msg_id)
    except Exception:
        return ""
    text = msg.content.replace(f"<@{bot_user_id}>", " ").replace(f"<@!{bot_user_id}>", " ")
    return re.sub(r"\s+", " ", text).strip()[:4000]


def _field(text: str, description: str | None = None, **kw) -> tuple[discord.ui.Label, discord.ui.TextInput]:
    """Поле формы: подпись (≤45) + подсказка под ней (≤100) + само поле ввода."""
    ti = discord.ui.TextInput(**kw)
    return discord.ui.Label(text=text[:45], description=(description or None) and description[:100],
                            component=ti), ti


class ComplaintModal(discord.ui.Modal):
    def __init__(self, venue: str, question_msg_id: int, situation: str):
        v = VENUES[venue]
        super().__init__(title=v["modal_title"][:45], timeout=900)
        self.venue, self.question_msg_id = venue, question_msg_id
        admin = venue == "admin"
        rows = [
            _field("Твой игровой ник" if admin else "Ты: имя фамилия, паспорт, телефон",
                   None if admin else "Данные персонажа, как в паспорте",
                   placeholder="John_Smith" if admin else "John_Smith, паспорт 123456, тел. 555-12-34",
                   max_length=200),
            _field(v["accused_label"], "Напиши всё, что знаешь — даже если не всё",
                   style=discord.TextStyle.paragraph, max_length=400,
                   placeholder="Mike_Brown, LSPD, офицер, жетон 1234"),
            _field("Когда это было", "Дата и время по МСК, хотя бы примерно",
                   placeholder="11.12.2026 около 21:30", max_length=100),
            _field("Что произошло", "Уже заполнено из твоего вопроса — дополни, если нужно",
                   style=discord.TextStyle.paragraph, max_length=4000, default=situation[:4000] or None,
                   placeholder="По порядку: где, что сделал сотрудник, что ты говорил"),
            _field("Доказательства и чего добиваешься",
                   "Ссылки на видео/скрины. Цель: компенсация, снять судимость, наказать…",
                   style=discord.TextStyle.paragraph, required=False, max_length=1000),
        ]
        (self.me, self.accused, self.when, self.what, self.proof) = (ti for _, ti in rows)
        for label, _ in rows:
            self.add_item(label)

    def fields(self) -> dict:
        return {
            "Заявитель (имя, паспорт, телефон)": self.me.value,
            "Ответчик / нарушитель": self.accused.value,
            "Дата и время": self.when.value,
            "Что произошло": self.what.value,
            "Доказательства и чего добивается игрок": self.proof.value,
        }

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        fields = self.fields()
        try:
            data, model = await draft(self.venue, fields, interaction.user.name)
        except Exception as e:
            await interaction.followup.send(f"❌ Не получилось составить документ: `{str(e)[:300]}`\n"
                                            "Попробуй ещё раз через минуту.", ephemeral=True)
            return
        if not data["questions"]:
            await publish(interaction, self.venue, data, self.question_msg_id, model)
            await interaction.followup.send("✅ Готово — опубликовал в канале.", ephemeral=True)
            return
        qs = "\n".join(f"• **{q['label']}** — {q.get('hint', '')}" for q in data["questions"])
        view = ClarifyView(self.venue, self.question_msg_id, fields, data, model, interaction.user.id)
        await interaction.followup.send(
            f"Почти готово. Чтобы документ приняли, не хватает:\n{qs}\n\n"
            "Нажми **«Дополнить»** и ответь, или опубликую как есть — недостающее останется в [скобках].",
            view=view, ephemeral=True)


class ClarifyModal(discord.ui.Modal):
    def __init__(self, parent: "ClarifyView"):
        super().__init__(title="Уточнения", timeout=900)
        self.parent = parent
        self.inputs = []
        for q in parent.data["questions"]:
            label, ti = _field(q["label"], q.get("hint"), style=discord.TextStyle.paragraph,
                               required=False, max_length=500)
            self.inputs.append((q["label"], ti))
            self.add_item(label)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        p = self.parent
        extra = [(label, ti.value) for label, ti in self.inputs]
        try:
            data, model = await draft(p.venue, p.fields, interaction.user.name, extra, allow_questions=False)
        except Exception as e:
            await interaction.followup.send(f"❌ Не получилось составить документ: `{str(e)[:300]}`",
                                            ephemeral=True)
            return
        p.stop()
        await publish(interaction, p.venue, data, p.question_msg_id, model)
        await interaction.followup.send("✅ Готово — опубликовал в канале.", ephemeral=True)


class ClarifyView(discord.ui.View):
    def __init__(self, venue, question_msg_id, fields, data, model, author_id):
        super().__init__(timeout=900)
        self.venue, self.question_msg_id, self.fields = venue, question_msg_id, fields
        self.data, self.model, self.author_id = data, model, author_id

    @discord.ui.button(label="Дополнить", emoji="✍️", style=discord.ButtonStyle.primary)
    async def more(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ClarifyModal(self))

    @discord.ui.button(label="Опубликовать как есть", style=discord.ButtonStyle.secondary)
    async def as_is(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        self.stop()
        await publish(interaction, self.venue, self.data, self.question_msg_id, self.model)
        await interaction.followup.send("✅ Опубликовал в канале.", ephemeral=True)

    async def on_timeout(self):
        self.clear_items()


class ComplaintButton(discord.ui.DynamicItem[discord.ui.Button],
                      template=r"cmp:(?P<venue>[a-z]+):(?P<uid>\d+):(?P<qid>\d+)"):
    """Кнопка под ответом ассистента. Нажать может только тот, кто задал вопрос."""

    def __init__(self, venue: str, author_id: int, question_msg_id: int):
        v = VENUES[venue]
        super().__init__(discord.ui.Button(
            label=v["button"], emoji=v["emoji"], style=discord.ButtonStyle.secondary,
            custom_id=f"cmp:{venue}:{author_id}:{question_msg_id}"))
        self.venue, self.author_id, self.question_msg_id = venue, author_id, question_msg_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        venue = match["venue"]
        if venue not in VENUES:
            venue = "sud"
        return cls(venue, int(match["uid"]), int(match["qid"]))

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Это кнопка для того, кто задал вопрос. Опиши свою ситуацию боту — и у тебя будет своя.",
                ephemeral=True)
            return
        situation = await _question_text(interaction.channel, self.question_msg_id, interaction.client.user.id)
        await interaction.response.send_modal(ComplaintModal(self.venue, self.question_msg_id, situation))


def buttons_view(venues: list[str], author_id: int, question_msg_id: int) -> discord.ui.View | None:
    if not venues:
        return None
    view = discord.ui.View(timeout=None)
    for i, venue in enumerate(venues[:3]):
        item = ComplaintButton(venue, author_id, question_msg_id)
        if i == 0:
            item.item.style = discord.ButtonStyle.primary  # рекомендованный вариант
        view.add_item(item)
    return view


def setup(bot) -> None:
    bot.add_dynamic_items(ComplaintButton)
