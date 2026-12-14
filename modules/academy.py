"""
Academy -- academy members hand in reports for tasks (picked from a list the
admins set up on the site or in /панель_настройки; proofs are links to
screenshots/videos). Ticket managers approve or reject them in a separate
channel, an approval adds "academy points" (their own counter, unrelated to
💎/chips). When a member reaches the threshold the reviewers are pinged.
No slash commands: a persistent panel view plus DynamicItem review buttons,
so everything survives restarts.
"""

import asyncio
import datetime
import json
import time
from urllib.parse import urlparse

import discord
from discord import ui
from discord.ext import commands

from core import db, embeds, modules
from legacy.state import admin_roles, extra_admin_roles, roster_settings, ticket_manager_roles, ticket_ping_role

db.register_schema("""
CREATE TABLE IF NOT EXISTS academy_reports (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id          INTEGER NOT NULL,
    user_id           INTEGER NOT NULL,
    user_name         TEXT,
    task_name         TEXT NOT NULL,
    points            INTEGER NOT NULL,
    proofs            TEXT NOT NULL,
    comment           TEXT,
    status            TEXT NOT NULL DEFAULT 'pending',
    reviewer_id       INTEGER,
    reviewer_name     TEXT,
    reason            TEXT,
    report_channel_id INTEGER,
    report_message_id INTEGER,
    review_channel_id INTEGER,
    review_message_id INTEGER,
    created_ts        INTEGER NOT NULL,
    decided_ts        INTEGER
);
CREATE INDEX IF NOT EXISTS academy_reports_status ON academy_reports (guild_id, status);
CREATE INDEX IF NOT EXISTS academy_reports_user ON academy_reports (guild_id, user_id);
CREATE TABLE IF NOT EXISTS academy_points (
    guild_id           INTEGER NOT NULL,
    user_id            INTEGER NOT NULL,
    points             INTEGER NOT NULL DEFAULT 0,
    threshold_notified INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
);
CREATE TABLE IF NOT EXISTS academy_threads (
    guild_id  INTEGER NOT NULL,
    user_id   INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
CREATE TABLE IF NOT EXISTS academy_panels (
    guild_id   INTEGER PRIMARY KEY,
    channel_id INTEGER,
    message_id INTEGER
);
""")

_bot = None   # выставляет cog; нужен on_save, чтобы найти guild


def _on_save(guild_id: int, cfg: dict) -> None:
    """После сохранения настроек (сайт или /панель_настройки) обновить панель в канале."""
    if not cfg.get("enabled") or _bot is None or get_panel(guild_id) is None:
        return
    guild = _bot.get_guild(guild_id)
    if guild is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(refresh_panel(guild))


MODULE = modules.register(modules.Module(
    key="academy", title="Академия", icon="🎓", category="team", default_enabled=False,
    description="Отчёты академии: участники сдают задания со ссылками на доказательства, тикет-менеджеры одобряют, баллы копятся до порога перевода.",
    fields=[
        {"key": "reports_channel", "label": "Канал отчётов", "type": "channel", "kind": "text", "default": None,
         "help": "Здесь только панель академии: отчёты сюда не пишутся, их видят лишь проверяющие. Писать участникам лучше запретить."},
        {"key": "review_channel", "label": "Канал проверки", "type": "channel", "kind": "text", "default": None,
         "help": "Сюда приходят отчёты с кнопками «Одобрить/Отклонить»."},
        {"key": "submit_roles", "label": "Кто сдаёт отчёты", "type": "roles", "default": [],
         "help": "Пусто — роль академии из «Состава семьи». Админы могут всегда."},
        {"key": "reviewer_roles", "label": "Кто проверяет", "type": "roles", "default": [],
         "help": "Пусто — роль тикет-менеджера. Админы могут всегда."},
        {"key": "review_ping_roles", "label": "Кого пинговать о новом отчёте", "type": "roles", "default": [],
         "help": "Пусто — как в заявках в семью: роль для тега в тикетах, а если её нет — тикет-менеджер."},
        {"key": "tasks", "label": "Задания", "type": "rules", "max": 25, "default": [], "item_fields": [
            {"key": "name", "label": "Название", "type": "text", "default": ""},
            {"key": "points", "label": "Баллы", "type": "number", "min": 1, "max": 100000, "default": 1},
            {"key": "description", "label": "Описание", "type": "text", "default": ""},
            {"key": "example_url", "label": "Пример (ссылка)", "type": "text", "default": ""}]},
        {"key": "threshold", "label": "Баллов для перевода", "type": "number", "default": 0, "min": 0, "max": 10000000,
         "help": "0 — не уведомлять."},
        {"key": "threshold_ping_roles", "label": "Кого пинговать при достижении порога", "type": "roles", "default": [],
         "help": "Пусто — тех, кто проверяет."},
        {"key": "panel_text", "label": "Текст панели", "type": "longtext",
         "default": "Выполняй задания, сдавай отчёты кнопкой ниже и копи баллы академии."},
        {"key": "panel_image", "label": "Картинка панели (ссылка)", "type": "text", "default": ""},
        {"key": "dm_notify", "label": "Сообщать участнику в ЛС о решении", "type": "bool", "default": True},
    ],
    tables=[
        {"id": "pending", "title": "На проверке", "columns": [
            {"key": "id", "label": "#"}, {"key": "user", "label": "Участник"}, {"key": "task", "label": "Задание"},
            {"key": "points", "label": "Баллы"}, {"key": "created", "label": "Сдан", "format": "time"}]},
        {"id": "top", "title": "Топ академии", "columns": [
            {"key": "user", "label": "Участник"}, {"key": "points", "label": "Баллы"}]},
        {"id": "history", "title": "История (последние 100)", "columns": [
            {"key": "id", "label": "#"}, {"key": "user", "label": "Участник"}, {"key": "task", "label": "Задание"},
            {"key": "points", "label": "Баллы"}, {"key": "status", "label": "Статус"}, {"key": "reviewer", "label": "Проверил"},
            {"key": "reason", "label": "Причина"}, {"key": "decided", "label": "Решено", "format": "time"}]},
    ],
    on_save=_on_save,
))

STATUS = {"pending": ("⏳ На проверке", 0xFEE75C), "approved": ("✅ Одобрено", 0x3BA55D), "rejected": ("❌ Отклонено", 0xED4245)}
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
MAX_PROOFS = 5


# ── pure helpers (unit-tested) ──────────────────────────────────────────────

def plural_points(n: int) -> str:
    """балл / балла / баллов для числа n."""
    n = abs(int(n))
    if 11 <= n % 100 <= 14:
        return "баллов"
    if n % 10 == 1:
        return "балл"
    if 2 <= n % 10 <= 4:
        return "балла"
    return "баллов"


def parse_proofs(text: str) -> list[str]:
    """Ссылки по одной на строку: от 1 до 5, каждая http(s):// и без пробелов. Иначе ValueError."""
    links = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not links:
        raise ValueError("Добавьте хотя бы одну ссылку на доказательство.")
    if len(links) > MAX_PROOFS:
        raise ValueError(f"Не больше {MAX_PROOFS} ссылок в одном отчёте.")
    for link in links:
        if not link.startswith(("http://", "https://")) or any(c.isspace() for c in link):
            raise ValueError(f"Это не ссылка: {link[:100]}\nКаждая ссылка — с новой строки и начинается с http:// или https://")
    return links


def is_image_url(url: str) -> bool:
    """Прямая ссылка на картинку (по расширению пути, без учёта query и регистра)."""
    try:
        path = urlparse(url or "").path
    except ValueError:
        return False
    return path.lower().endswith(IMAGE_EXT)


def _tasks(cfg: dict) -> list[dict]:
    """Задания из конфига без записей с пустым названием."""
    return [t for t in (cfg.get("tasks") or []) if str(t.get("name") or "").strip()]


def _find_task(cfg: dict, name: str) -> dict | None:
    return next((t for t in _tasks(cfg) if t["name"] == name), None)


# ── права ───────────────────────────────────────────────────────────────────

def _has_any(member, role_ids) -> bool:
    ids = {r for r in role_ids if r}
    return bool(ids) and any(r.id in ids for r in member.roles)


def _is_admin(member) -> bool:
    """is_admin по Member: право администратора или роль админа бота."""
    if member.guild_permissions.administrator:
        return True
    gid = member.guild.id
    return _has_any(member, [admin_roles.get(gid), *extra_admin_roles.get(gid, [])])


def _reviewer_role_ids(guild_id: int, cfg: dict) -> list[int]:
    if cfg.get("reviewer_roles"):
        return list(cfg["reviewer_roles"])
    tm = ticket_manager_roles.get(guild_id)
    return [tm] if tm else []


def _review_ping_role_ids(guild_id: int, cfg: dict) -> list[int]:
    """Кого тегать при новом отчёте. По умолчанию — как в заявках в семью (legacy/tickets.py)."""
    if cfg.get("review_ping_roles"):
        return list(cfg["review_ping_roles"])
    rid = ticket_ping_role.get(guild_id) or ticket_manager_roles.get(guild_id)
    return [rid] if rid else []


def can_submit(member, cfg: dict) -> bool:
    if _is_admin(member):
        return True
    if cfg.get("submit_roles"):
        return _has_any(member, cfg["submit_roles"])
    return _has_any(member, [(roster_settings.get(member.guild.id) or {}).get("academy_role_id")])


def can_review(member, cfg: dict) -> bool:
    if _is_admin(member):
        return True
    return _has_any(member, _reviewer_role_ids(member.guild.id, cfg))


# ── баллы ───────────────────────────────────────────────────────────────────

def get_points(guild_id: int, user_id: int) -> int:
    rows = db.query("SELECT points FROM academy_points WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    return rows[0]["points"] if rows else 0


def add_points(guild_id: int, user_id: int, delta: int) -> tuple[int, int]:
    """Прибавить (или снять) баллы, не ниже 0. Возвращает (было, стало)."""
    with db._lock:
        before = get_points(guild_id, user_id)
        after = max(0, before + int(delta))
        db.execute("INSERT INTO academy_points (guild_id, user_id, points) VALUES (?,?,?) "
                   "ON CONFLICT(guild_id, user_id) DO UPDATE SET points=excluded.points", (guild_id, user_id, after))
    return before, after


def reset_user(guild_id: int, user_id: int) -> None:
    db.execute("UPDATE academy_points SET points=0, threshold_notified=0 WHERE guild_id=? AND user_id=?", (guild_id, user_id))


def reset_all(guild_id: int) -> None:
    db.execute("UPDATE academy_points SET points=0, threshold_notified=0 WHERE guild_id=?", (guild_id,))


def check_threshold(guild_id: int, user_id: int, before: int, after: int, threshold: int) -> bool:
    """True один раз: порог задан, баллов не меньше порога и уведомления ещё не было (тогда помечает).
    `before` не важен: если порог опустили ниже уже набранного, уведомим при ближайшем начислении."""
    if not threshold or threshold <= 0 or after < threshold:
        return False
    cur = db.execute("UPDATE academy_points SET threshold_notified=1 "
                     "WHERE guild_id=? AND user_id=? AND threshold_notified=0", (guild_id, user_id))
    return cur.rowcount > 0


def top(guild_id: int, limit: int = 15) -> list[dict]:
    return [dict(r) for r in db.query("SELECT user_id, points FROM academy_points WHERE guild_id=? AND points>0 "
                                      "ORDER BY points DESC, user_id LIMIT ?", (guild_id, limit))]


# ── отчёты ──────────────────────────────────────────────────────────────────

def create_report(guild_id: int, member, task: dict, proofs: list[str], comment: str | None) -> int:
    return db.execute(
        "INSERT INTO academy_reports (guild_id, user_id, user_name, task_name, points, proofs, comment, created_ts) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (guild_id, member.id, member.display_name, task["name"], int(task["points"]),
         json.dumps(proofs, ensure_ascii=False), comment or None, int(time.time()))).lastrowid


def get_report(report_id: int) -> dict | None:
    rows = db.query("SELECT * FROM academy_reports WHERE id=?", (report_id,))
    return dict(rows[0]) if rows else None


def decide(report_id: int, status: str, reviewer, reason: str | None) -> tuple[dict, int | None, int | None]:
    """Атомарно закрыть отчёт (только если он ещё pending). При одобрении начисляет баллы.
    Возвращает (отчёт, было, стало); для отклонения было/стало — None."""
    with db._lock:
        cur = db.execute(
            "UPDATE academy_reports SET status=?, reviewer_id=?, reviewer_name=?, reason=?, decided_ts=? "
            "WHERE id=? AND status='pending'",
            (status, reviewer.id, reviewer.display_name, reason, int(time.time()), report_id))
        if cur.rowcount == 0:
            raise modules.ValidationError("Отчёт уже рассмотрен")
        row = get_report(report_id)
        before = after = None
        if status == "approved":
            before, after = add_points(row["guild_id"], row["user_id"], row["points"])
    return row, before, after


def build_report_embed(row: dict, member_mention: str) -> discord.Embed:
    label, color = STATUS[row["status"]]
    proofs = json.loads(row["proofs"]) if isinstance(row["proofs"], str) else list(row["proofs"])
    e = embeds.make(f"Отчёт #{row['id']} — {row['task_name']}"[:256], "", color)
    e.add_field(name="Участник", value=member_mention)
    e.add_field(name="Баллы", value=str(row["points"]))
    e.add_field(name="Статус", value=label)
    e.add_field(name="Доказательства", value=embeds.clip("\n".join(f"{i}. {u}" for i, u in enumerate(proofs, 1)), 1024) or "—",
                inline=False)
    if row.get("comment"):
        e.add_field(name="Комментарий", value=embeds.clip(row["comment"], 1024), inline=False)
    if row["status"] != "pending":
        e.add_field(name="Проверил", value=f"<@{row['reviewer_id']}>" if row.get("reviewer_id") else (row.get("reviewer_name") or "—"))
    if row["status"] == "rejected" and row.get("reason"):
        e.add_field(name="Причина", value=embeds.clip(row["reason"], 1024), inline=False)
    if proofs and is_image_url(proofs[0]):
        e.set_image(url=proofs[0])
    e.timestamp = datetime.datetime.fromtimestamp(row["created_ts"], tz=datetime.timezone.utc)
    return e


# ── панель ──────────────────────────────────────────────────────────────────

def get_panel(guild_id: int) -> dict | None:
    rows = db.query("SELECT * FROM academy_panels WHERE guild_id=? AND message_id IS NOT NULL", (guild_id,))
    return dict(rows[0]) if rows else None


def save_panel(guild_id: int, channel_id: int, message_id: int) -> None:
    db.execute("INSERT INTO academy_panels (guild_id, channel_id, message_id) VALUES (?,?,?) "
               "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, message_id=excluded.message_id",
               (guild_id, channel_id, message_id))


EMBED_BUDGET = 5800   # лимит Discord на весь эмбед — 6000 символов, оставляем запас на футер


def build_panel_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    text = cfg.get("panel_text") or ""
    if cfg.get("threshold"):
        text = (text + f"\n\nПорог перевода: {cfg['threshold']} {plural_points(cfg['threshold'])}").strip()
    e = embeds.make("🎓 Академия", embeds.clip(text, 2000), 0x5865F2)
    tasks = _tasks(cfg)[:25]
    for i, t in enumerate(tasks):
        value = embeds.clip(t.get("description") or "—", 200)
        if str(t.get("example_url") or "").startswith(("http://", "https://")):
            value += f" · [пример]({t['example_url']})"
        name = f"{t['name']} — {t['points']} {plural_points(t['points'])}"[:256]
        if len(e) + len(name) + len(value) > EMBED_BUDGET:
            e.add_field(name=f"…и ещё {len(tasks) - i}", value="Не поместились в панель — полный список в «Сдать отчёт».",
                        inline=False)
            break
        e.add_field(name=name, value=value[:1024], inline=False)
    if str(cfg.get("panel_image") or "").startswith(("http://", "https://")):
        e.set_image(url=cfg["panel_image"])
    return e


async def publish_panel(guild: discord.Guild) -> str:
    """Опубликовать панель в канале отчётов: в том же канале правим старое сообщение, иначе шлём новое."""
    cfg = modules.get_config(guild.id, "academy")
    ch = guild.get_channel(cfg["reports_channel"]) if cfg["reports_channel"] else None
    if ch is None or not hasattr(ch, "send"):
        raise modules.ValidationError("Сначала выберите канал отчётов")
    prev = await db.run(get_panel, guild.id)
    embed = build_panel_embed(guild, cfg)
    if prev and prev["channel_id"] == ch.id:
        try:
            msg = await ch.fetch_message(prev["message_id"])
            await msg.edit(embed=embed, view=PanelView())
            return f"Панель обновлена в #{ch.name}"
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
    try:
        msg = await ch.send(embed=embed, view=PanelView())
    except (discord.Forbidden, discord.HTTPException):
        raise modules.ValidationError("У бота нет прав писать в канал отчётов")
    if prev and prev["channel_id"] != ch.id:
        old_ch = guild.get_channel(prev["channel_id"])
        if old_ch is not None:
            try:
                await (await old_ch.fetch_message(prev["message_id"])).delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
    await db.run(save_panel, guild.id, ch.id, msg.id)
    return f"Панель опубликована в #{ch.name}"


async def refresh_panel(guild: discord.Guild) -> None:
    """Перерисовать сохранённую панель; если её нет — ничего не делать."""
    prev = await db.run(get_panel, guild.id)
    if prev is None:
        return
    ch = guild.get_channel(prev["channel_id"])
    if ch is None:
        return
    try:
        msg = await ch.fetch_message(prev["message_id"])
        await msg.edit(embed=build_panel_embed(guild, modules.get_config(guild.id, "academy")), view=PanelView())
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


# ── сдача отчёта ────────────────────────────────────────────────────────────

def _submit_error(guild: discord.Guild, member, cfg: dict) -> str | None:
    """Почему участник сейчас не может сдать отчёт (None — может)."""
    if not cfg["enabled"]:
        return "Академия выключена."
    for key, title in (("reports_channel", "канал отчётов"), ("review_channel", "канал проверки")):
        ch = guild.get_channel(cfg[key]) if cfg[key] else None
        if ch is None or not hasattr(ch, "send"):
            return f"Не настроен {title} — сообщите администрации."
    if not can_submit(member, cfg):
        return "Сдавать отчёты могут только участники академии."
    if not _tasks(cfg):
        return "Заданий пока нет — администрация их ещё не добавила."
    return None


async def submit_report(guild: discord.Guild, member, task: dict, proofs: list[str], comment: str | None) -> int:
    cfg = modules.get_config(guild.id, "academy")
    rev_ch = guild.get_channel(cfg["review_channel"])
    rid = await db.run(create_report, guild.id, member, task, proofs, comment)
    row = await db.run(get_report, rid)
    # отчёт видят только проверяющие: в общий канал отчётов (там панель) он не пишется
    try:
        ping_roles = [r for r in (guild.get_role(i) for i in _review_ping_role_ids(guild.id, cfg)) if r]
        rev_msg = await rev_ch.send(content=" ".join(r.mention for r in ping_roles) or None,
                                    embed=build_report_embed(row, member.mention), view=ReviewView(rid),
                                    allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=ping_roles))
    except (discord.Forbidden, discord.HTTPException):
        await db.run(db.execute, "DELETE FROM academy_reports WHERE id=?", (rid,))
        raise modules.ValidationError("У бота нет прав писать в канал проверки")
    await db.run(db.execute, "UPDATE academy_reports SET review_channel_id=?, review_message_id=? WHERE id=?",
                 (rev_ch.id, rev_msg.id, rid))
    return rid


class ReportModal(ui.Modal):
    def __init__(self, task_name: str):
        super().__init__(title=f"Отчёт: {task_name}"[:45])
        self.task_name = task_name
        # лимит Discord на подпись поля — 45 символов
        self.proofs = ui.TextInput(label="Доказательства (каждая ссылка с новой строки)", style=discord.TextStyle.paragraph,
                                   required=True, max_length=1500, placeholder="https://imgur.com/... или https://youtu.be/...")
        self.comment = ui.TextInput(label="Комментарий", style=discord.TextStyle.paragraph, required=False, max_length=500)
        self.add_item(self.proofs)
        self.add_item(self.comment)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            links = parse_proofs(self.proofs.value)
        except ValueError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        cfg = modules.get_config(interaction.guild_id, "academy")
        err = _submit_error(interaction.guild, interaction.user, cfg)
        if err:
            return await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        task = _find_task(cfg, self.task_name)
        if task is None:
            return await interaction.response.send_message("❌ Этого задания больше нет — откройте список заново.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            rid = await submit_report(interaction.guild, interaction.user, task, links, self.comment.value.strip() or None)
        except modules.ValidationError as exc:
            return await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        await interaction.followup.send(f"✅ Отчёт #{rid} отправлен на проверку. Его видят только проверяющие, "
                                        f"статус — в кнопке «Мои баллы».", ephemeral=True)


class TaskSelect(ui.Select):
    def __init__(self, tasks: list[dict]):
        self.tasks = tasks[:25]
        options = []
        for i, t in enumerate(self.tasks):
            desc = f"{t['points']} {plural_points(t['points'])}" + (f" · {t['description']}" if t.get("description") else "")
            options.append(discord.SelectOption(label=t["name"][:100], value=str(i), description=desc[:100]))
        super().__init__(placeholder="Выберите задание…", options=options)

    async def callback(self, interaction: discord.Interaction):
        task = self.tasks[int(self.values[0])]
        await interaction.response.send_modal(ReportModal(task["name"]))


class TaskSelectView(ui.View):
    def __init__(self, tasks: list[dict]):
        super().__init__(timeout=300)
        self.add_item(TaskSelect(tasks))


# ── мои баллы / топ ─────────────────────────────────────────────────────────

def _me_lines(guild_id: int, user_id: int, cfg: dict) -> list[str]:
    pts = get_points(guild_id, user_id)
    lines = [f"**Баллы академии:** {pts}"]
    if cfg.get("threshold"):
        lines.append(f"**Прогресс до перевода:** {pts} / {cfg['threshold']}")
    pending = db.query("SELECT COUNT(*) AS n FROM academy_reports WHERE guild_id=? AND user_id=? AND status='pending'",
                       (guild_id, user_id))[0]["n"]
    lines.append(f"**На проверке:** {pending}")
    recent = db.query("SELECT * FROM academy_reports WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
                      (guild_id, user_id))
    if recent:
        lines.append("\n**Последние отчёты:**")
        for r in recent:
            line = f"#{r['id']} {r['task_name']} — {STATUS[r['status']][0]}"
            if r["status"] == "approved":
                line += f" +{r['points']}"
            if r["status"] == "rejected" and r["reason"]:
                line += f" ({embeds.clip(r['reason'], 100)})"
            lines.append(line)
    return lines


async def my_points_embed(guild_id: int, user_id: int, cfg: dict) -> discord.Embed:
    """Эмбед «Мои баллы академии» — для кнопки панели и для личного кабинета."""
    lines = await db.run(_me_lines, guild_id, user_id, cfg)
    return embeds.make("📊 Мои баллы академии", embeds.clip("\n".join(lines), 4000), 0x5865F2)


class PanelView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="Сдать отчёт", emoji="📤", style=discord.ButtonStyle.success, custom_id="academy:submit")
    async def submit(self, interaction: discord.Interaction, button: ui.Button):
        cfg = modules.get_config(interaction.guild_id, "academy")
        err = _submit_error(interaction.guild, interaction.user, cfg)
        if err:
            return await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        await interaction.response.send_message("Выберите задание, по которому сдаёте отчёт:",
                                                view=TaskSelectView(_tasks(cfg)), ephemeral=True)

    @ui.button(label="Мои баллы", emoji="📊", style=discord.ButtonStyle.secondary, custom_id="academy:me")
    async def me(self, interaction: discord.Interaction, button: ui.Button):
        cfg = modules.get_config(interaction.guild_id, "academy")
        if not cfg["enabled"]:
            return await interaction.response.send_message("❌ Академия выключена.", ephemeral=True)
        e = await my_points_embed(interaction.guild_id, interaction.user.id, cfg)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @ui.button(label="Топ", emoji="🏆", style=discord.ButtonStyle.secondary, custom_id="academy:top")
    async def top(self, interaction: discord.Interaction, button: ui.Button):
        cfg = modules.get_config(interaction.guild_id, "academy")
        if not cfg["enabled"]:
            return await interaction.response.send_message("❌ Академия выключена.", ephemeral=True)
        rows = await db.run(top, interaction.guild_id, 15)
        text = "\n".join(f"**{i}.** <@{r['user_id']}> — {r['points']} {plural_points(r['points'])}"
                         for i, r in enumerate(rows, 1)) or "Пока ни у кого нет баллов академии."
        await interaction.response.send_message(embed=embeds.make("🏆 Топ академии", text, 0x5865F2), ephemeral=True)


# ── проверка ────────────────────────────────────────────────────────────────

async def _delete_message(guild: discord.Guild, ch_id, msg_id) -> None:
    ch = guild.get_channel(ch_id) if ch_id else None
    if ch is None or not msg_id:
        return
    try:
        await (await ch.fetch_message(msg_id)).delete()
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


async def _update_review_message(guild: discord.Guild, row: dict) -> None:
    """После решения отчёт остаётся в канале проверки: меняем статус в эмбеде и убираем кнопки."""
    ch = guild.get_channel(row["review_channel_id"]) if row["review_channel_id"] else None
    if ch is None or not row["review_message_id"]:
        return
    try:
        msg = await ch.fetch_message(row["review_message_id"])
        await msg.edit(embed=build_report_embed(row, f"<@{row['user_id']}>"), view=None)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


# ── ветка участника в канале проверки ───────────────────────────────────────

_thread_lock = asyncio.Lock()   # чтобы два одобрения подряд не создали две ветки одному человеку


def get_thread_id(guild_id: int, user_id: int) -> int | None:
    rows = db.query("SELECT thread_id FROM academy_threads WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    return rows[0]["thread_id"] if rows else None


def save_thread_id(guild_id: int, user_id: int, thread_id: int | None) -> None:
    if thread_id is None:
        db.execute("DELETE FROM academy_threads WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    else:
        db.execute("INSERT INTO academy_threads (guild_id, user_id, thread_id) VALUES (?,?,?) "
                   "ON CONFLICT(guild_id, user_id) DO UPDATE SET thread_id=excluded.thread_id", (guild_id, user_id, thread_id))


async def _find_thread(guild: discord.Guild, thread_id: int):
    thread = guild.get_thread(thread_id) if hasattr(guild, "get_thread") else None
    if thread is not None:
        return thread
    try:
        return await guild.fetch_channel(thread_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


async def _user_thread(guild: discord.Guild, cfg: dict, user_id: int, name: str):
    """Ветка участника в канале проверки: берём сохранённую, а если её нет (удалили вручную) — создаём новую.
    None, если ветку не получилось создать (нет канала или прав)."""
    async with _thread_lock:
        tid = await db.run(get_thread_id, guild.id, user_id)
        thread = await _find_thread(guild, tid) if tid else None
        if thread is not None:
            return thread
        ch = guild.get_channel(cfg["review_channel"]) if cfg["review_channel"] else None
        if ch is None or not hasattr(ch, "create_thread"):
            return None
        me = getattr(guild, "me", None)
        if me is not None and hasattr(ch, "permissions_for"):
            perms = ch.permissions_for(me)
            if not (perms.create_public_threads and perms.send_messages_in_threads):
                print(f"WARNING: academy: у бота нет прав на ветки в канале проверки ({guild.name})")
                return None
        try:
            thread = await ch.create_thread(name=(name or str(user_id))[:100], type=discord.ChannelType.public_thread,
                                            auto_archive_duration=10080)
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"WARNING: academy: не удалось создать ветку для {user_id}: {exc}")
            return None
        await db.run(save_thread_id, guild.id, user_id, thread.id)
        return thread


async def _post_to_thread(guild: discord.Guild, cfg: dict, user_id: int, **send_kwargs) -> bool:
    """Отправить сообщение в ветку участника (создать при необходимости). True, если отправлено."""
    member = guild.get_member(user_id)
    name = member.display_name if member is not None else str(user_id)
    for _ in range(2):   # вторая попытка — если сохранённую ветку удалили, а кэш об этом не знал
        thread = await _user_thread(guild, cfg, user_id, name)
        if thread is None:
            return False
        try:
            await thread.send(**send_kwargs)
            return True
        except discord.NotFound:
            await db.run(save_thread_id, guild.id, user_id, None)
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"WARNING: academy: не удалось написать в ветку {thread.id}: {exc}")
            return False
    return False


async def remove_public_copies(guild: discord.Guild) -> int:
    """Убрать из общего канала отчётов копии, которые писали старые версии бота."""
    rows = await db.run(db.query, "SELECT id, report_channel_id, report_message_id FROM academy_reports "
                                  "WHERE guild_id=? AND report_message_id IS NOT NULL", (guild.id,))
    for r in rows:
        await _delete_message(guild, r["report_channel_id"], r["report_message_id"])
        await db.run(db.execute, "UPDATE academy_reports SET report_channel_id=NULL, report_message_id=NULL WHERE id=?", (r["id"],))
    return len(rows)


async def after_points(guild: discord.Guild, user_id: int, before: int, after: int) -> bool:
    """После любого начисления: если набран порог — один раз сообщить в канал проверки."""
    cfg = modules.get_config(guild.id, "academy")
    if not await db.run(check_threshold, guild.id, user_id, before, after, cfg["threshold"]):
        return False
    ch = guild.get_channel(cfg["review_channel"]) if cfg["review_channel"] else None
    role_ids = cfg["threshold_ping_roles"] or _reviewer_role_ids(guild.id, cfg)
    roles = [r for r in (guild.get_role(i) for i in role_ids) if r]
    text = f"🎉 <@{user_id}> набрал(а) {after}/{cfg['threshold']} баллов академии — можно рассматривать перевод."
    if roles:
        text += "\n" + " ".join(r.mention for r in roles)
    if ch is not None:   # пинг проверяющих остаётся в канале проверки, как раньше
        try:
            await ch.send(text, allowed_mentions=discord.AllowedMentions(everyone=False, users=[discord.Object(user_id)], roles=roles))
        except (discord.Forbidden, discord.HTTPException):
            pass
    # и копия в ветке участника, но без пинга ролей (проверяющих там уже оповестили выше)
    await _post_to_thread(guild, cfg, user_id, content=f"🎉 Набрано {after}/{cfg['threshold']} баллов академии — можно рассматривать перевод.",
                          allowed_mentions=discord.AllowedMentions.none())
    return True


async def review(guild: discord.Guild, report_id: int, status: str, reviewer, reason: str | None = None) -> dict:
    row, before, after = await db.run(decide, report_id, status, reviewer, reason)
    await _update_review_message(guild, row)
    cfg = modules.get_config(guild.id, "academy")
    member = guild.get_member(row["user_id"])
    if member is not None and cfg["dm_notify"]:
        if status == "approved":
            text = (f"✅ Ваш отчёт #{row['id']} «{row['task_name']}» на сервере **{guild.name}** одобрен: "
                    f"+{row['points']}, всего {after} {plural_points(after)} академии.")
        else:
            text = f"❌ Ваш отчёт #{row['id']} «{row['task_name']}» на сервере **{guild.name}** отклонён." + (f"\nПричина: {reason}" if reason else "")
        try:
            await member.send(text)
        except (discord.Forbidden, discord.HTTPException):
            pass
    if status == "approved":
        # одобренный отчёт копируется в ветку участника (отклонённые остаются только в канале проверки)
        await _post_to_thread(guild, cfg, row["user_id"], embed=build_report_embed(row, f"<@{row['user_id']}>"))
        await after_points(guild, row["user_id"], before, after)
    return row


class RejectModal(ui.Modal, title="Причина отказа"):
    reason = ui.TextInput(label="Причина", style=discord.TextStyle.paragraph, required=True, max_length=500)

    def __init__(self, report_id: int):
        super().__init__()
        self.report_id = report_id

    async def on_submit(self, interaction: discord.Interaction):
        if not can_review(interaction.user, modules.get_config(interaction.guild_id, "academy")):
            return await interaction.response.send_message("❌ Проверять отчёты могут только проверяющие академии.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            await review(interaction.guild, self.report_id, "rejected", interaction.user, self.reason.value.strip())
        except modules.ValidationError as exc:
            return await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        await interaction.followup.send(f"❌ Отчёт #{self.report_id} отклонён", ephemeral=True)


class ApproveButton(ui.DynamicItem[ui.Button], template=r"academy:approve:(?P<id>\d+)"):
    def __init__(self, report_id: int):
        super().__init__(ui.Button(label="Одобрить", emoji="✅", style=discord.ButtonStyle.success,
                                   custom_id=f"academy:approve:{report_id}"))
        self.report_id = report_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        if not can_review(interaction.user, modules.get_config(interaction.guild_id, "academy")):
            return await interaction.response.send_message("❌ Проверять отчёты могут только проверяющие академии.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            await review(interaction.guild, self.report_id, "approved", interaction.user)
        except modules.ValidationError as exc:
            return await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        await interaction.followup.send(f"✅ Отчёт #{self.report_id} одобрен", ephemeral=True)


class RejectButton(ui.DynamicItem[ui.Button], template=r"academy:reject:(?P<id>\d+)"):
    def __init__(self, report_id: int):
        super().__init__(ui.Button(label="Отклонить", emoji="❌", style=discord.ButtonStyle.danger,
                                   custom_id=f"academy:reject:{report_id}"))
        self.report_id = report_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        if not can_review(interaction.user, modules.get_config(interaction.guild_id, "academy")):
            return await interaction.response.send_message("❌ Проверять отчёты могут только проверяющие академии.", ephemeral=True)
        await interaction.response.send_modal(RejectModal(self.report_id))


class ReviewView(ui.View):
    def __init__(self, report_id: int):
        super().__init__(timeout=None)
        self.add_item(ApproveButton(report_id))
        self.add_item(RejectButton(report_id))


class Academy(commands.Cog):
    def __init__(self, bot):
        global _bot
        self.bot = bot
        _bot = bot

    async def cog_load(self):
        self.bot.add_view(PanelView())
        self.bot.add_dynamic_items(ApproveButton, RejectButton)

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            n = await remove_public_copies(guild)
            if n:
                print(f"OK: academy: убрано {n} отчётов из общего канала ({guild.name})")


# ── сайт: таблицы и действия ────────────────────────────────────────────────

def _name(guild, uid):
    m = guild.get_member(uid)
    return f"{m.display_name} ({uid})" if m else f"[{uid}]"


def _pending_table(guild):
    return [{"id": r["id"], "user": _name(guild, r["user_id"]), "task": r["task_name"], "points": r["points"],
             "created": r["created_ts"]}
            for r in db.query("SELECT * FROM academy_reports WHERE guild_id=? AND status='pending' ORDER BY id", (guild.id,))]


def _top_table(guild):
    return [{"user": _name(guild, r["user_id"]), "points": r["points"]} for r in top(guild.id, 100)]


def _history_table(guild):
    return [{"id": r["id"], "user": _name(guild, r["user_id"]), "task": r["task_name"], "points": r["points"],
             "status": STATUS[r["status"]][0], "reviewer": r["reviewer_name"], "reason": r["reason"], "decided": r["decided_ts"]}
            for r in db.query("SELECT * FROM academy_reports WHERE guild_id=? AND status!='pending' "
                              "ORDER BY decided_ts DESC, id DESC LIMIT 100", (guild.id,))]


modules.register_table("academy", "pending", _pending_table)
modules.register_table("academy", "top", _top_table)
modules.register_table("academy", "history", _history_table)


async def _act_publish(ctx, p):
    return await publish_panel(ctx.guild)


async def _act_give(ctx, p):
    if ctx.guild.get_member(int(p["user"])) is None:
        raise modules.ValidationError("Участник не найден на сервере")
    before, after = await db.run(add_points, ctx.guild.id, int(p["user"]), int(p["amount"]))
    await after_points(ctx.guild, int(p["user"]), before, after)
    return f"Выдано {int(p['amount'])}: теперь {after} {plural_points(after)}"


async def _act_take(ctx, p):
    before, after = await db.run(add_points, ctx.guild.id, int(p["user"]), -int(p["amount"]))
    return f"Снято {before - after}: теперь {after} {plural_points(after)}"


async def _act_reset_user(ctx, p):
    await db.run(reset_user, ctx.guild.id, int(p["user"]))
    return "Баллы академии участника обнулены"


async def _act_reset_all(ctx, p):
    await db.run(reset_all, ctx.guild.id)
    return "Баллы академии обнулены у всех"


_USER = {"key": "user", "label": "Участник", "type": "user"}
_AMOUNT = {"key": "amount", "label": "Сколько баллов", "type": "number", "min": 1, "max": 1000000}

MODULE.actions.extend([
    modules.Action("publish", "Опубликовать / обновить панель", _act_publish),
    modules.Action("give", "Выдать баллы академии", _act_give, params=[_USER, _AMOUNT]),
    modules.Action("take", "Снять баллы академии", _act_take, params=[_USER, _AMOUNT], danger=True),
    modules.Action("reset_user", "Обнулить участника", _act_reset_user, params=[_USER], danger=True,
                   confirm="Обнулить баллы академии у этого участника?"),
    modules.Action("reset_all", "Обнулить всех", _act_reset_all, danger=True, confirm="Обнулить баллы академии у всех?"),
])


async def setup(bot):
    await bot.add_cog(Academy(bot))
