"""
macros.py — игровые макросы GTA5RP (отыгровки) для ассистента: собрать по просьбе игрока и разобрать присланные.

Формат игры: «bm2:» + LZString.compressToBase64(JSON) без «=» в конце, JSON —
  ["Название", [["chat_rp_me", ["текст"]], ["police_search", []], ...]]
Старый формат — просто base64(JSON) без префикса, шаги объектами {"id": ..., "params": [...]}; его только читаем.

Как это выглядит для игрока: «дай макрос на обыск» → модель пишет пару слов и блок
  [[МАКРОС: Обыск]]
  /do Латексные перчатки надеты на руки.
  /me прохлопал(а) одежду человека напротив
  !обыск
  [[/МАКРОС]]
Бот вырезает блок, показывает шаги карточкой, а следующим сообщением — сам код (простым текстом, чтобы
его можно было скопировать целиком и на телефоне). Кодирует бот, не модель: LZ-String нейросеть не осилит.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import re

import discord

# Действия, которые бот умеет собирать. Ключ — как модель пишет шаг, значение — id действия в игре.
# Новые id брать только из настоящих макросов игры: с неизвестным id игра может не принять весь макрос.
CHAT_COMMANDS = {
    "/say": "chat_def",      # обычная речь персонажа
    "/me": "chat_rp_me",
    "/do": "chat_rp_do",
}
GAME_ACTIONS = {  # шаг без текста: «!обыск»
    "обыск": "police_search",
}
_ID_LABEL = {v: k for k, v in CHAT_COMMANDS.items()} | {v: f"!{k}" for k, v in GAME_ACTIONS.items()}

BLOCK_RE = re.compile(r"\[\[\s*МАКРОС\s*:\s*([^\]\n]*)\]\]\s*\n(.*?)\n?\s*\[\[\s*/\s*МАКРОС\s*\]\]",
                      re.IGNORECASE | re.DOTALL)
BM2_RE = re.compile(r"bm2:[A-Za-z0-9+/]+=*")
# старый формат: base64 от JSON-массива, начинается с «[» → «W»
B64_RE = re.compile(r"(?<![A-Za-z0-9+/:])W[A-Za-z0-9+/]{40,}={0,2}")
REQUEST_RE = re.compile(r"макрос|бинд|отыгровк|отыграт", re.IGNORECASE)
MAX_NAME = 60
MAX_STEPS = 200
CODE_MESSAGE_LIMIT = 1900   # длиннее — отправляем файлом

_KEY = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="


# ──────────────────────────────────────────────────────────────
# LZString (compressToBase64 / decompressFromBase64), работает с UTF-16, как JS-строки
# ──────────────────────────────────────────────────────────────

def _to_units(s: str) -> list[str]:
    b = s.encode("utf-16-le", "surrogatepass")
    return [chr(int.from_bytes(b[i:i + 2], "little")) for i in range(0, len(b), 2)]


def _from_units(units: str) -> str:
    return units.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def lz_compress_b64(text: str) -> str:
    d: dict[str, int] = {}
    fresh: set[str] = set()   # символы, ещё не выведенные явно
    w = ""
    enlarge, dsize, nbits = 2, 3, 2
    out: list[str] = []
    val = pos = 0

    def put(v: int, n: int) -> None:
        nonlocal val, pos
        for _ in range(n):
            val = (val << 1) | (v & 1)
            v >>= 1
            if pos == 5:
                out.append(_KEY[val])
                val = pos = 0
            else:
                pos += 1

    def emit(token: str) -> None:
        nonlocal enlarge, nbits
        if token in fresh:
            code = ord(token)
            if code < 256:
                put(0, nbits)
                put(code, 8)
            else:
                put(1, nbits)
                put(code, 16)
            enlarge -= 1
            if enlarge == 0:
                enlarge, nbits = 1 << nbits, nbits + 1
            fresh.discard(token)
        else:
            put(d[token], nbits)
        enlarge -= 1
        if enlarge == 0:
            enlarge, nbits = 1 << nbits, nbits + 1

    for c in _to_units(text):
        if c not in d:
            d[c] = dsize
            dsize += 1
            fresh.add(c)
        wc = w + c
        if wc in d:
            w = wc
        else:
            emit(w)
            d[wc] = dsize
            dsize += 1
            w = c
    if w:
        emit(w)
    put(2, nbits)
    while True:
        val <<= 1
        if pos == 5:
            out.append(_KEY[val])
            break
        pos += 1
    return "".join(out)


def lz_decompress_b64(data: str) -> str | None:
    data = data.rstrip("=")
    if not data or any(ch not in _KEY for ch in data):
        return None
    vals = [_KEY.index(ch) for ch in data]
    st = {"val": vals[0], "pos": 32, "idx": 1}

    def bits(n: int) -> int:
        b, p = 0, 1
        while p != 1 << n:
            r = st["val"] & st["pos"]
            st["pos"] >>= 1
            if st["pos"] == 0:
                st["pos"] = 32
                st["val"] = vals[st["idx"]] if st["idx"] < len(vals) else 0
                st["idx"] += 1
            if r:
                b |= p
            p <<= 1
        return b

    d: dict[int, str] = {}
    dsize, enlarge, nbits = 4, 4, 3
    kind = bits(2)
    if kind == 2:
        return ""
    w = chr(bits(8 if kind == 0 else 16))
    d[3] = w
    res = [w]
    while True:
        if st["idx"] > len(vals) + 1:
            return None
        c = bits(nbits)
        if c in (0, 1):
            d[dsize] = chr(bits(8 if c == 0 else 16))
            c = dsize
            dsize += 1
            enlarge -= 1
        elif c == 2:
            return _from_units("".join(res))
        if enlarge == 0:
            enlarge, nbits = 1 << nbits, nbits + 1
        if c in d:
            entry = d[c]
        elif c == dsize:
            entry = w + w[0]
        else:
            return None
        res.append(entry)
        d[dsize] = w + entry[0]
        dsize += 1
        enlarge -= 1
        w = entry
        if enlarge == 0:
            enlarge, nbits = 1 << nbits, nbits + 1


# ──────────────────────────────────────────────────────────────
# Макрос ↔ код
# ──────────────────────────────────────────────────────────────

Step = tuple[str, list]


def encode(name: str, steps: list[Step]) -> str:
    payload = json.dumps([name, [[sid, params] for sid, params in steps]],
                         ensure_ascii=False, separators=(",", ":"))
    return "bm2:" + lz_compress_b64(payload)


def _parse_payload(raw: str | None) -> tuple[str, list[Step]] | None:
    try:
        data = json.loads(raw or "")
    except ValueError:
        return None
    if not (isinstance(data, list) and len(data) == 2 and isinstance(data[0], str)
            and isinstance(data[1], list)):
        return None
    steps: list[Step] = []
    for s in data[1]:
        if isinstance(s, list) and len(s) == 2 and isinstance(s[0], str) and isinstance(s[1], list):
            steps.append((s[0], s[1]))
        elif isinstance(s, dict) and isinstance(s.get("id"), str):
            steps.append((s["id"], s.get("params") if isinstance(s.get("params"), list) else []))
        else:
            return None
    return data[0], steps


def decode(code: str) -> tuple[str, list[Step]] | None:
    """Код из игры (bm2:… или старый base64) → (название, шаги); None — если это не макрос."""
    code = code.strip()
    if code.startswith("bm2:"):
        return _parse_payload(lz_decompress_b64(code[4:]))
    try:
        raw = base64.b64decode(code + "=" * (-len(code) % 4), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    return _parse_payload(raw)


def step_text(sid: str, params: list) -> str:
    """Шаг так, как его видит игрок: «/me достал планшет», «!обыск»; незнакомое действие — как есть."""
    label = _ID_LABEL.get(sid)
    args = " ".join(str(p) for p in params)
    if label:
        return f"{label} {args}".rstrip()
    return f"[{sid}] {args}".rstrip()


def find_codes(text: str) -> list[tuple[str, str, list[Step]]]:
    """Все макросы в сообщении игрока → [(код как был в тексте, название, шаги)]."""
    found = []
    for m in list(BM2_RE.finditer(text)) + list(B64_RE.finditer(text)):
        dec = decode(m.group(0))
        if dec:
            found.append((m.group(0), *dec))
    return found


def replace_codes(text: str) -> tuple[str, str | None]:
    """Вырезает коды из вопроса (чтобы не съедали лимит длины) → (вопрос, блок расшифровки для модели)."""
    found = find_codes(text)
    if not found:
        return text, None
    blocks = []
    for i, (code, name, steps) in enumerate(found, 1):
        text = text.replace(code, f"(макрос «{name}»)")
        lines = "\n".join(step_text(sid, params) for sid, params in steps)
        blocks.append(f"[[МАКРОС: {name}]]\n{lines}\n[[/МАКРОС]]")
    block = ("МАКРОС ИЗ СООБЩЕНИЯ ИГРОКА (бот расшифровал код; «[id]» — действие, которое бот пока не "
             "умеет собирать):\n\n" + "\n\n".join(blocks))
    return text, block


def is_request(text: str) -> bool:
    return bool(REQUEST_RE.search(text))


# ──────────────────────────────────────────────────────────────
# Ответ модели → макросы
# ──────────────────────────────────────────────────────────────

def parse_line(line: str) -> Step | None:
    line = line.strip().lstrip("-•*0123456789.) ").strip().strip("`")
    if not line:
        return None
    if line.startswith("!"):
        sid = GAME_ACTIONS.get(line[1:].strip().lower())
        return (sid, []) if sid else None
    cmd, _, rest = line.partition(" ")
    sid = CHAT_COMMANDS.get(cmd.lower())
    rest = rest.strip()
    return (sid, [rest]) if sid and rest else None


def extract(answer: str) -> tuple[str, list[dict]]:
    """Вырезает из ответа блоки [[МАКРОС]] → (текст без них, [{name, steps, skipped}])."""
    found = []
    for m in BLOCK_RE.finditer(answer):
        name = m.group(1).strip()[:MAX_NAME] or "Макрос"
        steps, skipped = [], []
        for line in m.group(2).splitlines():
            if not line.strip():
                continue
            step = parse_line(line)
            if step:
                steps.append(step)
            else:
                skipped.append(line.strip())
        if steps:
            found.append({"name": name, "steps": steps[:MAX_STEPS], "skipped": skipped})
    clean = BLOCK_RE.sub("", answer)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, found


def preview_embeds(macro: dict, split) -> list[discord.Embed]:
    """Карточка «как выглядит макрос»: шаги по порядку. split — функция резки длинного текста."""
    lines = [f"`{i}.` {step_text(sid, params)}" for i, (sid, params) in enumerate(macro["steps"], 1)]
    embeds = []
    for i, part in enumerate(split("\n".join(lines))):
        embeds.append(discord.Embed(
            title=f"🎬 Макрос: {macro['name']}" if i == 0 else None,
            description=part, color=0x5865F2,
        ))
    last = embeds[-1]
    if macro["skipped"]:
        last.add_field(
            name="⚠️ Не вошло в код",
            value=("\n".join(f"• {s[:120]}" for s in macro["skipped"][:8])
                   + "\nЭти действия бот пока не умеет собирать.")[:1024],
            inline=False,
        )
    last.set_footer(text="Код — следующим сообщением: скопируй его целиком и вставь в игре")
    return embeds


def code_message(macro: dict) -> dict:
    """kwargs для отправки кода: простым текстом (копируется целиком) или файлом, если длинный."""
    code = encode(macro["name"], macro["steps"])
    if len(code) <= CODE_MESSAGE_LIMIT:
        return {"content": code}
    safe = re.sub(r"[^\w\-]+", "_", macro["name"]).strip("_") or "macro"
    return {
        "content": "📎 Код длинный, поэтому файлом: открой его и скопируй всё содержимое.",
        "file": discord.File(io.BytesIO(code.encode("utf-8")), filename=f"{safe}.txt"),
    }


def _allowed_list() -> str:
    chat = ", ".join(CHAT_COMMANDS)
    acts = ", ".join(f"!{k}" for k in GAME_ACTIONS)
    return f"{chat}; игровые действия без текста: {acts}"


# Добавляется в инструкцию ассистента.
PROMPT_RULE = (
    "\n• МАКРОСЫ: если игрок просит макрос, бинд или отыгровку — напиши 1–2 предложения (что делает "
    "макрос и когда его включать) и дай сам макрос блоком:\n"
    "[[МАКРОС: короткое название]]\n/me ...\n/do ...\n[[/МАКРОС]]\n"
    "Одна строка — один шаг, без нумерации и пояснений внутри блока. Разрешены только: "
    + _allowed_list() + ". /say — то, что персонаж говорит вслух; /me — действие от третьего лица в прошедшем времени, без имени и с "
    "маленькой буквы, через «(а)» для любого пола («достал(а) планшет»); /do — факт с большой буквы и "
    "с точкой. Пример: «/do Чемодан со спец. средствами находится в багажнике.» → «/me открыл(а) "
    "багажник и взял(а) чемодан» → «/me достал(а) магнитный порошок и обработал(а) им замок» → «/do На "
    "замке имеются следы взлома.». Обращения и формулировки по закону (права, Миранда, требования) бери из кодексов. "
    "Если для отыгровки нужно действие, которого нет в списке, — сделай макрос без него и скажи, "
    "что его придётся сделать руками. Бот сам превратит блок в код для игры; код НЕ пиши. "
    "Если игрок прислал код макроса, бот расшифрует его в блок «МАКРОС ИЗ СООБЩЕНИЯ ИГРОКА»: объясни, "
    "что он делает; если игрок просит его изменить — дай исправленный блок целиком."
)
