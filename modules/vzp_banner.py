"""
VZP banners -- after every finished VZP of our own family on Murrieta the bot
posts a banner (core/vzp_card.py) with a short caption to the chosen channel.

The bot reads the public pages of vzp-gta5rp.com itself (core/vzp_site.py), one
list page every few minutes plus one page per new fight of ours. Only fights
that ended after the module was switched on are posted; after a restart the
missed ones are caught up (not older than CATCH_UP_H hours).
"""

import asyncio
import io
import random
import time
from datetime import datetime

import aiohttp
import discord
from discord.ext import commands, tasks

from core import db, modules, vzp_card, vzp_site

THEME = "moriarty"              # theme of the banner and the family name
SERVER = "Murrieta"
KEY = "vzp_banner"
CATCH_UP_H = 6
MAX_PAGES = 5
LONGEST_FIGHT = 60 * 60          # the list is sorted by start: look this much further back than the last poll
DETAIL_TRIES = 4                 # a page without stats yet is retried this many polls
SEND_TRIES = 5
BLOCK_PAUSE = 30 * 60            # after a 403/429 leave the site alone this long

db.register_schema("""
CREATE TABLE IF NOT EXISTS vzp_banner_state (
    guild_id  INTEGER PRIMARY KEY,
    since     INTEGER NOT NULL,
    last_poll INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS vzp_banner_seen (
    guild_id INTEGER NOT NULL,
    event_id TEXT    NOT NULL,
    ts       INTEGER NOT NULL,
    fight    TEXT    NOT NULL,
    status   TEXT    NOT NULL,
    PRIMARY KEY (guild_id, event_id)
);
""")


def _forget_when_off(guild_id: int, cfg: dict) -> None:
    """Switched off: drop the start mark, so switching on later doesn't post what was missed."""
    if not cfg["enabled"]:
        db.execute("DELETE FROM vzp_banner_state WHERE guild_id=?", (guild_id,))
    elif not db.query("SELECT 1 FROM vzp_banner_state WHERE guild_id=?", (guild_id,)):
        _start(guild_id)


def _start(guild_id: int) -> dict:
    now = int(time.time())
    db.execute("INSERT OR IGNORE INTO vzp_banner_state (guild_id, since, last_poll) VALUES (?,?,?)", (guild_id, now, now))
    return {"since": now, "last_poll": now}


MODULE = modules.register(modules.Module(
    key=KEY, title="Баннеры ВЗП", icon="🏆", category="family",
    description=f"После каждого ВЗП семьи {vzp_card.THEMES[THEME]['name']} на {SERVER} бот публикует баннер: победа или поражение, счёт, "
                "статистика игроков, MVP. Публикуются только бои, закончившиеся после включения.",
    fields=[
        {"key": "channel", "label": "Канал для баннеров", "type": "channel", "kind": "text", "default": None, "group": "Публикация",
         "help": "Боту нужны права «Отправлять сообщения» и «Прикреплять файлы»"},
        {"key": "results", "label": "Какие бои публиковать", "type": "select", "default": "all", "group": "Публикация",
         "options": [{"value": "all", "label": "Все"}, {"value": "win", "label": "Только победы"}, {"value": "loss", "label": "Только поражения"}]},
        {"key": "caption", "label": "Подпись под баннером", "type": "bool", "default": True, "group": "Публикация",
         "help": "Результат, карта, формат, MVP, HS% и ссылка на бой"},
        {"key": "mention_roles", "label": "Роли для тега", "type": "roles", "default": [], "group": "Публикация"},
        {"key": "footer", "label": "Текст внизу баннера слева", "type": "text", "default": "", "group": "Вид",
         "help": f"Пусто — «{vzp_card.THEMES[THEME]['footer']}»"},
        {"key": "interval", "label": "Как часто проверять сайт, минут", "type": "number", "default": 3, "min": 2, "max": 60, "group": "Опрос"},
    ],
    on_save=_forget_when_off,
    tables=[
        {"id": "status", "title": "Состояние", "columns": [{"key": "what", "label": "Что"}, {"key": "value", "label": "Значение"}]},
        {"id": "recent", "title": "Последние бои", "columns": [
            {"key": "ts", "label": "Когда", "format": "time"}, {"key": "fight", "label": "Бой"}, {"key": "status", "label": "Итог"}]},
    ],
))


def caption(event: dict, us: str) -> str:
    """Same lines as on famqstats, but from our side."""
    d, them = event["detail"], "defense" if us == "attack" else "attack"
    won = d["attacker_won"] == (us == "attack")
    esc = discord.utils.escape_markdown
    score = f" {d[f'kills_{us}']}:{d[f'kills_{them}']}" if None not in (d.get(f"kills_{us}"), d.get(f"kills_{them}")) else ""
    lines = [f"{'🏆 **ПОБЕДА**' if won else '💀 **ПОРАЖЕНИЕ**'}{score} против **{esc(event[them])}**"]
    kind, _, size = (x.strip() for x in (d.get("map_label") or event.get("map") or "").partition("·"))
    info = [f"📍 {event['point']}" if event.get("point") else "", f"🗺 {kind} ({size})" if size else f"🗺 {kind}" if kind else "",
            f"👥 {d['format']}" if d.get("format") else "",
            f"⏱ {event['duration_min']} мин" if event.get("duration_min") is not None else "",
            f"🕒 {event['started'][11:16]} МСК"]
    lines.append(" · ".join(x for x in info if x))
    is_mvp, best = vzp_card.best_player(us, d.get(f"players_{us}") or [], d.get("mvp"))
    if best:
        k = best["kills"]
        lines.append(f"⭐ {'MVP боя' if is_mvp else 'Лучший у нас'}: {esc(best['name'])} — {k} "
                     f"{vzp_site.plural(k, 'убийство', 'убийства', 'убийств')}, {vzp_card.num(best['damage'])} урона")
    if d.get(f"hs_{us}") and d.get(f"hs_{them}"):
        lines.append(f"🎯 HS%: {d[f'hs_{us}']} — {d[f'hs_{them}']}")
    lines.append(f"🔗 [Ссылка на бой](<{event['url']}>)")
    return "\n".join(lines)


def _ended(row: dict) -> float:
    return (vzp_site.ended_at(row) or row["started"]).timestamp()


def wanted(row: dict, since: float, now: float) -> bool:
    """Our fight on our server that ended after switching on and is not too old to post."""
    return (row["server"].strip().lower() == SERVER.lower() and vzp_card.side_of(row, THEME) is not None
            and _ended(row) >= max(since, now - CATCH_UP_H * 3600))


class VzpBanner(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.next_poll = 0.0
        self.last_error = None
        self.tries: dict[tuple[int, str, str], int] = {}

    async def cog_load(self):
        self.loop.start()

    async def cog_unload(self):
        self.loop.cancel()

    def _active(self) -> list[tuple[discord.Guild, dict]]:
        out = []
        for guild in self.bot.guilds:
            cfg = modules.get_config(guild.id, KEY)
            if cfg["enabled"] and cfg["channel"]:
                out.append((guild, cfg))
        return out

    async def fetch_rows(self, session, back_to: float) -> list[dict]:
        """List pages until one reaches back_to (normally just the first)."""
        rows: dict[str, dict] = {}
        for page in range(1, MAX_PAGES + 1):
            if page > 1:
                await asyncio.sleep(2)
            try:
                got = await vzp_site.fetch_finished(session, page)
            except vzp_site.VzpLayoutChanged:
                if page == 1:
                    raise
                break
            rows.update((r["id"], r) for r in got)
            if min(r["started"].timestamp() for r in got) < back_to:
                break
        return list(rows.values())

    async def poll(self, active: list[tuple[discord.Guild, dict]]) -> int:
        """One pass over the site for all guilds; returns how many banners were sent."""
        now = time.time()
        states = {}
        for guild, _ in active:
            got = await db.run(db.query, "SELECT since, last_poll FROM vzp_banner_state WHERE guild_id=?", (guild.id,))
            states[guild.id] = dict(got[0]) if got else await db.run(_start, guild.id)
        back_to = max(min(s["last_poll"] for s in states.values()), now - CATCH_UP_H * 3600) - LONGEST_FIGHT
        sent = 0
        async with aiohttp.ClientSession() as session:
            rows = await self.fetch_rows(session, back_to)
            details: dict[str, dict | None] = {}
            for guild, cfg in active:
                seen = {r["event_id"] for r in await db.run(db.query, "SELECT event_id FROM vzp_banner_seen WHERE guild_id=?", (guild.id,))}
                fresh = [r for r in rows if r["id"] not in seen and wanted(r, states[guild.id]["since"], now)]
                waiting = False
                for row in sorted(fresh, key=_ended):
                    if row["id"] not in details:
                        await asyncio.sleep(2)
                        details[row["id"]] = await vzp_site.fetch_event(session, row["id"])
                    done, ok = await self.handle(guild, cfg, row, details[row["id"]])
                    waiting |= not done
                    sent += ok
                if not waiting:          # an unfinished fight keeps the mark, so it can't slip off the read pages
                    await db.run(db.execute, "UPDATE vzp_banner_state SET last_poll=? WHERE guild_id=?", (int(now), guild.id))
        return sent

    async def handle(self, guild, cfg: dict, row: dict, detail: dict | None) -> tuple[bool, bool]:
        """(finished with this fight, banner sent)."""
        us = vzp_card.side_of(row, THEME)
        fight = f"{row['attack']} vs {row['defense']} · {row['point']}"
        if detail is None:
            if self._again(guild.id, row["id"], "detail", DETAIL_TRIES):
                return False, False
            await self._mark(guild.id, row, fight, "нет статистики на сайте")
            return True, False
        won = detail["attacker_won"] == (us == "attack")
        result = "победа" if won else "поражение"
        if cfg["results"] != "all" and (cfg["results"] == "win") != won:
            await self._mark(guild.id, row, fight, f"{result}, не публикуется")
            return True, False
        event = {**row, "started": row["started"].isoformat(), "detail": detail}
        try:
            channel = guild.get_channel(cfg["channel"])
            if channel is None:
                raise RuntimeError(f"канал {cfg['channel']} не найден")
            png = await asyncio.to_thread(vzp_card.render, THEME, event, us, cfg["footer"].strip() or None)
            roles = [discord.Object(r) for r in cfg["mention_roles"]]
            text = "\n".join(x for x in (" ".join(f"<@&{r.id}>" for r in roles), caption(event, us) if cfg["caption"] else "") if x)
            await channel.send(content=text or None, file=discord.File(io.BytesIO(png), f"vzp_{row['id'][:8]}.png"),
                               allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=roles))
        except Exception as e:                      # one bad fight must not block the ones behind it
            self._note(f"{fight}: {type(e).__name__}: {e}")
            if self._again(guild.id, row["id"], "send", SEND_TRIES):
                return False, False
            await self._mark(guild.id, row, fight, f"{result}, не отправилось")
            return True, False
        await self._mark(guild.id, row, fight, f"{result}, отправлено")
        print(f"[vzp_banner] отправлено: {fight} ({result})")
        return True, True

    def _again(self, guild_id: int, event_id: str, what: str, limit: int) -> bool:
        k = (guild_id, event_id, what)
        self.tries[k] = self.tries.get(k, 0) + 1
        if self.tries[k] < limit:
            return True
        self.tries.pop(k)
        return False

    async def _mark(self, guild_id: int, row: dict, fight: str, status: str) -> None:
        await db.run(db.execute, "INSERT OR REPLACE INTO vzp_banner_seen (guild_id, event_id, ts, fight, status) VALUES (?,?,?,?,?)",
                     (guild_id, row["id"], int(row["started"].timestamp()), fight, status))

    def _note(self, message: str) -> None:
        self.last_error = f"{datetime.now(vzp_site.MSK):%d.%m %H:%M} {message}"[:300]
        print(f"WARNING: vzp_banner: {message}")

    @tasks.loop(seconds=30)
    async def loop(self):
        if time.time() < self.next_poll:
            return
        active = self._active()
        if not active:
            return
        pause = min(cfg["interval"] for _, cfg in active) * 60 + random.uniform(0, 20)
        try:
            await self.poll(active)
        except vzp_site.VzpBlocked as e:
            pause = BLOCK_PAUSE
            self._note(f"сайт отказал ({e}), пауза {BLOCK_PAUSE // 60} мин")
        except Exception as e:
            self._note(f"{type(e).__name__}: {e}")
        self.next_poll = time.time() + pause

    @loop.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


_cog: VzpBanner | None = None


def _status(guild):
    st = db.query("SELECT since, last_poll FROM vzp_banner_state WHERE guild_id=?", (guild.id,))
    when = lambda ts: datetime.fromtimestamp(ts, vzp_site.MSK).strftime("%d.%m %H:%M МСК")
    return [{"what": "Следит с", "value": when(st[0]["since"]) if st else "выключено"},
            {"what": "Последняя удачная проверка сайта", "value": when(st[0]["last_poll"]) if st else "—"},
            {"what": "Последняя ошибка", "value": (_cog and _cog.last_error) or "нет"}]


def _recent(guild):
    return [dict(r) for r in db.query("SELECT ts, fight, status FROM vzp_banner_seen WHERE guild_id=? ORDER BY ts DESC LIMIT 50", (guild.id,))]


modules.register_table(KEY, "status", _status)
modules.register_table(KEY, "recent", _recent)


async def setup(bot):
    global _cog
    _cog = VzpBanner(bot)
    await bot.add_cog(_cog)
