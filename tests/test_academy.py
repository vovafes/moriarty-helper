"""Run: venv/bin/python -m tests.test_academy   (academy reports, points, threshold, panel)"""
import asyncio, os, tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())            # legacy state must never touch the real data.json
import sys; sys.path.insert(0, str(ROOT))

import discord
from core import db, modules
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")
import legacy.state as st
from modules import academy as ac

G = 1

class H(NS):
    __hash__ = lambda s: hash(s.id)
class Role(H):
    @property
    def mention(self): return f"<@&{self.id}>"
class Member:
    def __init__(self, uid, name="u", roles=(), admin=False):
        self.id, self.display_name, self.mention = uid, name, f"<@{uid}>"
        self.roles = list(roles); self.dms = []; self.guild = guild
        self.guild_permissions = NS(administrator=admin)
    def __str__(self): return self.display_name
    async def send(self, text=None, **kw): self.dms.append(text)
class Msg:
    def __init__(self, ch, i, content=None, **kw): self.ch, self.id, self.content, self.kw, self.edits, self.deleted = ch, i, content, kw, [], False
    async def edit(self, **kw): self.edits.append(kw); self.kw.update(kw)
    async def delete(self): self.deleted = True
class Chan:
    def __init__(self, i, name="chan"): self.id, self.name, self.mention, self.msgs = i, name, f"<#{i}>", {}
    async def send(self, content=None, **kw):
        m = Msg(self, self.id * 1000 + len(self.msgs) + 1, content, **kw); self.msgs[m.id] = m; return m
    async def fetch_message(self, i):
        if i not in self.msgs: raise discord.NotFound(NS(status=404, reason="nf"), "nf")
        return self.msgs[i]
    @property
    def last(self): return list(self.msgs.values())[-1]
    async def create_thread(self, name, type=None, auto_archive_duration=None):
        if not THREAD_PERMS["create"]: raise discord.Forbidden(NS(status=403, reason="f"), "no perms")
        t = Chan(900 + next(THREAD_IDS), name); THREADS[t.id] = t; return t
    def permissions_for(self, me): return NS(create_public_threads=THREAD_PERMS["create"], send_messages_in_threads=True)
THREADS, THREAD_PERMS, THREAD_IDS = {}, {"create": True}, __import__("itertools").count()
class Guild:
    id = G; name = "Fam"
    def get_thread(self, i): return THREADS.get(i)
    async def fetch_channel(self, i):
        if i not in THREADS: raise discord.NotFound(NS(status=404, reason="nf"), "nf")
        return THREADS[i]
    def get_role(self, i): return ROLES.get(i)
    def get_channel(self, i): return CHANS.get(i)
    def get_member(self, i): return MEMBERS.get(i)

guild = Guild()
academy_role, tm_role, sub_role, rev_role, ping_role, admin_role = (Role(id=i, name=f"r{i}") for i in (10, 11, 12, 13, 14, 15))
ROLES = {r.id: r for r in (academy_role, tm_role, sub_role, rev_role, ping_role, admin_role)}
reports, review, other = Chan(70, "reports"), Chan(71, "review"), Chan(72, "other")
CHANS = {c.id: c for c in (reports, review, other)}
cadet = Member(1, "cadet", [academy_role]); tm = Member(2, "tm", [tm_role]); nobody = Member(3, "nobody")
boss = Member(4, "boss", admin=True); botadmin = Member(5, "botadmin", [admin_role])
MEMBERS = {m.id: m for m in (cadet, tm, nobody, boss, botadmin)}
cfg = lambda: modules.get_config(G, "academy")
setc = lambda **kw: modules.set_config(G, "academy", kw)

# ── pure helpers
assert ac.parse_proofs(" https://imgur.com/a.png \n\n http://youtu.be/x\n") == ["https://imgur.com/a.png", "http://youtu.be/x"]
for bad in ("", "  \n ", "imgur.com/a.png", "https://a.b/c d", "ftp://x", "\n".join(f"https://x/{i}" for i in range(6))):
    try: ac.parse_proofs(bad); assert False, bad
    except ValueError as exc: assert str(exc)
assert len(ac.parse_proofs("\n".join(f"https://x/{i}" for i in range(5)))) == 5
assert ac.is_image_url("https://i.imgur.com/a.PNG?x=1") and ac.is_image_url("http://x/y.jpeg#f") and ac.is_image_url("https://x/a.webp")
assert not ac.is_image_url("https://youtu.be/abc") and not ac.is_image_url("https://x/a.png/view") and not ac.is_image_url("https://x/?f=a.png")
assert [ac.plural_points(n) for n in (0, 1, 2, 4, 5, 11, 12, 14, 21, 22, 25, 101, 111, 1000)] == \
    ["баллов", "балл", "балла", "балла", "баллов", "баллов", "баллов", "баллов", "балл", "балла", "баллов", "балл", "баллов", "баллов"]

# ── settings: tasks coerce through set_config
assert cfg()["enabled"] is False and cfg()["tasks"] == [] and cfg()["dm_notify"] is True
setc(tasks=[{"name": "Патруль", "points": "5", "description": "час патруля"}, {"name": "", "points": 3},
            {"name": "Стрельба", "points": None, "example_url": "https://x/ex"}])
t = cfg()["tasks"]
assert t[0] == {"name": "Патруль", "points": 5, "description": "час патруля", "example_url": ""}
assert t[2]["points"] == 1 and t[2]["description"] == ""                          # default for missing number
assert [x["name"] for x in ac._tasks(cfg())] == ["Патруль", "Стрельба"]              # empty name ignored
for bad in ([{"name": "a", "points": 0}], [{"name": "a", "points": 100001}], [{"name": "a"}] * 26, "x", [1]):
    try: setc(tasks=bad); assert False, bad
    except modules.ValidationError: pass
try: setc(threshold=-1); assert False
except modules.ValidationError: pass

# ── core on_save hook: called after a real change, errors are swallowed
calls = []
modules.register(modules.Module(key="_t_hook", title="t", description="", category="tools",
                                fields=[{"key": "x", "label": "x", "type": "number", "default": 0}],
                                on_save=lambda gid, c: calls.append((gid, c["x"]))))
modules.set_config(G, "_t_hook", {"x": 1}); modules.set_config(G, "_t_hook", {"x": 1})
assert calls == [(G, 1)]                                                          # no change -> no hook
def boom(gid, c): raise RuntimeError("boom")
modules.REGISTRY["_t_hook"].on_save = boom
assert modules.set_config(G, "_t_hook", {"x": 2})["x"] == 2 and modules.get_config(G, "_t_hook")["x"] == 2
del modules.REGISTRY["_t_hook"]
assert modules.REGISTRY["academy"].on_save is ac._on_save

# ── permissions
c = cfg()
assert not ac.can_submit(cadet, c) and ac.can_submit(boss, c) and not ac.can_review(tm, c)  # nothing configured -> admins only
st.roster_settings[G] = {"academy_role_id": 10}; st.ticket_manager_roles[G] = 11
assert ac.can_submit(cadet, c) and not ac.can_submit(nobody, c) and not ac.can_submit(tm, c)
assert ac.can_review(tm, c) and not ac.can_review(cadet, c) and ac.can_review(boss, c)
st.admin_roles[G] = 15
assert ac.can_submit(botadmin, c) and ac.can_review(botadmin, c)
c2 = {**c, "submit_roles": [12], "reviewer_roles": [13]}
assert not ac.can_submit(cadet, c2) and not ac.can_review(tm, c2)                # explicit roles replace the fallback
nobody.roles = [sub_role, rev_role]
assert ac.can_submit(nobody, c2) and ac.can_review(nobody, c2)
nobody.roles = []

# ── points
assert ac.get_points(G, 50) == 0
assert ac.add_points(G, 50, 7) == (0, 7) and ac.add_points(G, 50, -3) == (7, 4) and ac.add_points(G, 50, -100) == (4, 0)
ac.add_points(G, 50, 9); ac.add_points(G, 51, 2); ac.add_points(2, 50, 5)
assert [r["user_id"] for r in ac.top(G)] == [50, 51]
ac.reset_user(G, 50); assert ac.get_points(G, 50) == 0 and ac.get_points(G, 51) == 2
ac.reset_all(G); assert ac.get_points(G, 51) == 0 and ac.get_points(2, 50) == 5 and ac.top(G) == []

# ── threshold
b, a = ac.add_points(G, 60, 8)
assert not ac.check_threshold(G, 60, b, a, 10)                                    # below
b, a = ac.add_points(G, 60, 4)
assert ac.check_threshold(G, 60, b, a, 10)                                        # crossed: once
b, a = ac.add_points(G, 60, 4); assert not ac.check_threshold(G, 60, b, a, 10)    # already notified
assert not ac.check_threshold(G, 60, b, a, 0)                                     # threshold 0 = off
b, a = ac.add_points(G, 61, 50); assert not ac.check_threshold(G, 61, b, a, 0)
b, a = ac.add_points(G, 61, 1); assert ac.check_threshold(G, 61, b, a, 40)        # threshold lowered below current points
ac.reset_user(G, 60); b, a = ac.add_points(G, 60, 12); assert ac.check_threshold(G, 60, b, a, 10)  # reset clears the flag
ac.reset_all(G)


def inter(user, message=None):
    out = []
    async def send_message(text=None, **kw): out.append({**kw, "content": text} if kw.get("view") or kw.get("embed") else text)
    async def send_modal(m): out.append(m)
    async def defer(**kw): pass
    async def followup(text=None, **kw): out.append(text)
    return NS(guild=guild, guild_id=G, user=user, message=message,
              response=NS(send_message=send_message, send_modal=send_modal, defer=defer),
              followup=NS(send=followup)), out


async def submit(user, links, comment=""):
    view = ac.PanelView()
    i, out = inter(user); await view.submit.callback(i)
    if not isinstance(out[-1], dict):
        return out[-1]
    sel = out[-1]["view"].children[0]; sel._values = ["0"]
    i, out = inter(user); await sel.callback(i)
    modal = out[-1]; assert isinstance(modal, ac.ReportModal) and modal.title == "Отчёт: Патруль"
    modal.proofs._value, modal.comment._value = links, comment
    i, out = inter(user); await modal.on_submit(i)
    return out[-1]


async def main():
    # submit blocked while off / unconfigured
    assert "выключена" in await submit(cadet, "https://x/a.png")
    setc(enabled=True)
    assert "канал отчётов" in await submit(cadet, "https://x/a.png")
    setc(reports_channel=70, review_channel=71, threshold=10, threshold_ping_roles=[14])
    assert "только участники" in await submit(nobody, "https://x/a.png")
    assert "не ссылка" in await submit(cadet, "imgur.com/a")

    # on_save: no panel yet -> nothing scheduled; panel via the site action
    ac._bot = NS(get_guild=lambda gid: guild if gid == G else None)
    ctx = modules.ActionContext(guild=guild, bot=None, user_id=9, user_name="adm")
    assert "опубликована" in await modules.run_action("academy", "publish", {}, ctx)
    panel = reports.last; e = panel.kw["embed"]
    assert e.title == "🎓 Академия" and "Порог перевода: 10 баллов" in e.description
    assert e.fields[0].name == "Патруль — 5 баллов" and e.fields[0].value == "час патруля"
    assert e.fields[1].name == "Стрельба — 1 балл" and "[пример](https://x/ex)" in e.fields[1].value
    assert [b.custom_id for b in panel.kw["view"].children] == ["academy:submit", "academy:me", "academy:top"]
    assert "обновлена" in await modules.run_action("academy", "publish", {}, ctx) and reports.last is panel
    setc(panel_text="Новый текст")
    for _ in range(200):                                                          # refresh runs as a task
        if panel.kw["embed"].description.startswith("Новый текст"): break
        await asyncio.sleep(0.01)
    assert panel.kw["embed"].description.startswith("Новый текст")                  # on_save refreshed the panel
    setc(reports_channel=72)
    await modules.run_action("academy", "publish", {}, ctx)
    assert panel.deleted and other.last.kw["embed"].title == "🎓 Академия"        # moved: new message, old deleted
    setc(reports_channel=70)
    await modules.run_action("academy", "publish", {}, ctx)

    # submit a report
    panel_now = reports.last
    assert (await submit(cadet, "https://i.imgur.com/a.png\nhttps://youtu.be/x", "сделал")).startswith("✅ Отчёт #")
    row = db.query("SELECT * FROM academy_reports ORDER BY id DESC LIMIT 1")[0]
    assert row["status"] == "pending" and row["points"] == 5 and row["task_name"] == "Патруль" and row["comment"] == "сделал"
    rev_msg = review.msgs[row["review_message_id"]]
    assert row["report_message_id"] is None and reports.last is panel_now                # в общий канал отчёт не пишется
    assert rev_msg.kw["embed"].image.url == "https://i.imgur.com/a.png"
    assert [b.custom_id for b in rev_msg.kw["view"].children] == [f"academy:approve:{row['id']}", f"academy:reject:{row['id']}"]
    assert "1. https://i.imgur.com/a.png\n2. https://youtu.be/x" in [f.value for f in rev_msg.kw["embed"].fields]
    # пинг как в заявках в семью: роль тега тикетов нет -> тикет-менеджер
    assert rev_msg.content == "<@&11>" and [r.id for r in rev_msg.kw["allowed_mentions"].roles] == [11]

    # task deleted while the form was open
    view = ac.PanelView(); i, out = inter(cadet); await view.submit.callback(i)
    sel = out[-1]["view"].children[0]; sel._values = ["0"]; i, out = inter(cadet); await sel.callback(i); modal = out[-1]
    saved = cfg()["tasks"]; setc(tasks=saved[1:])
    modal.proofs._value = "https://x/1"; i, out = inter(cadet); await modal.on_submit(i)
    assert "больше нет" in out[-1]
    setc(tasks=saved)

    # review: rights, approve, double decision
    approve = ac.ApproveButton(row["id"])
    i, out = inter(cadet); await approve.callback(i); assert "только проверяющие" in out[-1]
    i, out = inter(tm); await approve.callback(i); assert "одобрен" in out[-1]
    assert ac.get_points(G, 1) == 5 and not rev_msg.deleted and "+5" in cadet.dms[-1]
    e = rev_msg.edits[-1]; assert e["view"] is None and "✅ Одобрено" in [f.value for f in e["embed"].fields]   # отчёт остался, статус обновлён
    th = THREADS[ac.get_thread_id(G, 1)]; assert th.name == "cadet" and th.last.kw["embed"].title.startswith(f"Отчёт #{row['id']}")
    i, out = inter(boss); await approve.callback(i); assert "уже рассмотрен" in out[-1] and ac.get_points(G, 1) == 5
    try: ac.decide(row["id"], "rejected", tm, "x"); assert False
    except modules.ValidationError: pass

    # reject with reason; ping: роль тега тикетов, затем своя настройка
    st.ticket_ping_role[G] = 14
    await submit(cadet, "https://x/1")
    rid = db.query("SELECT MAX(id) AS i FROM academy_reports")[0]["i"]
    rev_msg = review.msgs[ac.get_report(rid)["review_message_id"]]
    assert rev_msg.content == "<@&14>"
    setc(review_ping_roles=[13, 14]); assert ac._review_ping_role_ids(G, cfg()) == [13, 14]
    setc(review_ping_roles=[]); st.ticket_ping_role.pop(G)
    i, out = inter(tm); await ac.RejectButton(rid).callback(i); modal = out[-1]
    assert isinstance(modal, ac.RejectModal)
    modal.reason._value = "нет видео"; i, out = inter(tm); await modal.on_submit(i)
    r = ac.get_report(rid)
    assert r["status"] == "rejected" and r["reason"] == "нет видео" and r["reviewer_id"] == 2 and ac.get_points(G, 1) == 5
    assert "нет видео" in cadet.dms[-1] and not rev_msg.deleted
    e = rev_msg.edits[-1]; assert e["view"] is None and "❌ Отклонено" in [f.value for f in e["embed"].fields]
    assert len(THREADS) == 1 and len(th.msgs) == 1                                  # отклонённые в ветку не попадают

    # threshold: 5 + 5 = 10 -> one ping in the review channel
    await submit(cadet, "https://x/2")
    rid = db.query("SELECT MAX(id) AS i FROM academy_reports")[0]["i"]
    n = len(review.msgs)
    i, out = inter(tm); await ac.ApproveButton(rid).callback(i)
    ping = review.last
    assert len(review.msgs) == n + 1 and "набрал(а) 10/10" in ping.content and "<@&14>" in ping.content
    assert [r.id for r in ping.kw["allowed_mentions"].roles] == [14]
    assert len(THREADS) == 1 and len(th.msgs) == 3 and "10/10" in th.last.content     # отчёт + порог в ветке, один раз
    assert th.last.kw["allowed_mentions"].roles is False                              # в ветке роли не пингуются

    # ветку удалили вручную -> при следующем одобрении тихо создаётся новая; нет прав -> отчёт всё равно одобрен
    del THREADS[th.id]
    await submit(cadet, "https://x/9"); rid9 = db.query("SELECT MAX(id) AS i FROM academy_reports")[0]["i"]
    i, out = inter(tm); await ac.ApproveButton(rid9).callback(i); assert "одобрен" in out[-1]
    th2 = THREADS[ac.get_thread_id(G, 1)]; assert th2.id != th.id and th2.last.kw["embed"].title.startswith(f"Отчёт #{rid9}")
    THREAD_PERMS["create"] = False; del THREADS[th2.id]
    await submit(cadet, "https://x/10"); rid10 = db.query("SELECT MAX(id) AS i FROM academy_reports")[0]["i"]
    i, out = inter(tm); await ac.ApproveButton(rid10).callback(i); assert "одобрен" in out[-1] and ac.get_report(rid10)["status"] == "approved"
    assert not THREADS
    THREAD_PERMS["create"] = True
    db.execute("UPDATE academy_points SET points=10, threshold_notified=1 WHERE user_id=1")   # вернуть 10, порог уже отмечен
    n = len(review.msgs)
    await modules.run_action("academy", "give", {"user": "1", "amount": 3}, ctx)
    assert ac.get_points(G, 1) == 13 and len(review.msgs) == n and len(th2.msgs) == 1   # notified only once

    # manual give also checks the threshold (fallback ping: reviewers / ticket manager)
    setc(threshold_ping_roles=[])
    assert "Выдано 12" in await modules.run_action("academy", "give", {"user": "3", "amount": 12}, ctx)
    assert "<@&11>" in review.last.content and "<@3>" in review.last.content
    assert "Снято 12" in await modules.run_action("academy", "take", {"user": "3", "amount": 50}, ctx)

    # me / top
    view = ac.PanelView()
    i, out = inter(cadet); await view.me.callback(i)
    d = out[-1]["embed"].description
    assert "**Баллы академии:** 13" in d and "13 / 10" in d and "**На проверке:** 0" in d and "нет видео" in d
    i, out = inter(cadet); await view.top.callback(i)
    assert out[-1]["embed"].description.startswith("**1.** <@1> — 13 баллов")

    # site tables
    assert ac._top_table(guild) == [{"user": "cadet (1)", "points": 13}]
    hist = ac._history_table(guild)
    assert len(hist) == 5 and {h["status"] for h in hist} == {"✅ Одобрено", "❌ Отклонено"} and all(h["decided"] for h in hist)
    await submit(cadet, "https://x/3")
    assert [p["task"] for p in ac._pending_table(guild)] == ["Патруль"]
    for t in modules.REGISTRY["academy"].tables:
        assert ("academy", t["id"]) in modules.TABLE_PROVIDERS
    desc = modules.describe("academy")
    assert [a["key"] for a in desc["actions"]] == ["publish", "give", "take", "reset_user", "reset_all"]

    await modules.run_action("academy", "reset_user", {"user": "1"}, ctx); assert ac.get_points(G, 1) == 0
    await modules.run_action("academy", "give", {"user": "1", "amount": 10}, ctx)
    await modules.run_action("academy", "reset_all", {}, ctx); assert ac.top(G) == []

    # копии отчётов в общем канале от старой версии бота убираются при запуске
    old = await reports.send(embed=discord.Embed(title="old"))
    db.execute("UPDATE academy_reports SET report_channel_id=70, report_message_id=? WHERE id=?", (old.id, rid))
    assert await ac.remove_public_copies(guild) == 1 and old.deleted
    assert ac.get_report(rid)["report_message_id"] is None and await ac.remove_public_copies(guild) == 0

    # панель с 25 длинными заданиями и длинным текстом не превышает лимит эмбеда Discord (6000)
    big = {"panel_text": "т" * 4000, "threshold": 100, "panel_image": "не ссылка",
           "tasks": [{"name": f"Задание {i} " + "н" * 80, "points": 5, "description": "о" * 500,
                      "example_url": "javascript:alert(1)" if i == 0 else "https://ex.com/a.png"} for i in range(25)]}
    pe = ac.build_panel_embed(guild, big)
    assert len(pe) <= 6000 and pe.image.url is None
    assert "javascript:" not in "".join(f.value for f in pe.fields)
    assert pe.fields[-1].name.startswith("…и ещё")

asyncio.run(main())
print("academy tests OK")
