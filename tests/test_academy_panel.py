"""Run: venv/bin/python -m tests.test_academy_panel   (academy screens in /панель_настройки + Discord UI limits)"""
import asyncio, os, tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())            # legacy state must never touch the real data.json
import sys; sys.path.insert(0, str(ROOT))

import discord
from discord import ui
from core import db, modules
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")
import legacy.settings_panel as sp
from modules import academy as ac

G = 1


class Guild:
    id = G; name = "Fam"; icon = None
    roles = []; channels = []; text_channels = []; members = []; member_count = 0
    def get_role(self, i): return None
    def get_channel(self, i): return None
    def get_member(self, i): return None


guild = Guild()


class Resp:
    def __init__(self): self.sent = []
    async def send_message(self, content=None, **kw): self.sent.append(content)
    async def edit_message(self, **kw): self.sent.append(kw)
    async def send_modal(self, modal): self.sent.append(modal)
    async def defer(self, **kw): pass


class Msg:
    def __init__(self): self.edits = []
    async def edit(self, **kw): self.edits.append(kw)


def inter():
    return NS(guild=guild, guild_id=G, user=NS(id=9, __str__=lambda s: "admin"), response=Resp(), message=Msg())


def check_limits(items, where):
    """Discord rejects the whole message/modal (400) when any of these limits is broken."""
    for it in items:
        # TextInput.label в discord.py 2.7 помечен deprecated (и сам включает предупреждение) — читаем из компонента
        label = it._underlying.label if isinstance(it, ui.TextInput) else getattr(it, "label", None)
        if isinstance(it, ui.TextInput):
            assert label and len(label) <= 45, (where, "TextInput label > 45", label)
            assert len(it.placeholder or "") <= 100, (where, "placeholder > 100", it.placeholder)
        elif isinstance(it, ui.Button):
            assert len(label or "") <= 80, (where, "button label > 80", label)
        elif isinstance(it, ui.Select) or isinstance(it, (ui.RoleSelect, ui.ChannelSelect)):
            assert len(it.placeholder or "") <= 150, (where, "select placeholder > 150", it.placeholder)
            for o in getattr(it, "options", []):
                assert len(o.label) <= 100 and len(o.description or "") <= 100, (where, "option too long", o.label)


def check_view(view, where):
    assert len(view.children) <= 25, (where, "too many components")
    rows = {}
    for c in view.children:
        rows[c.row] = rows.get(c.row, 0) + (5 if isinstance(c, ui.Select) or isinstance(c, (ui.RoleSelect, ui.ChannelSelect)) else 1)
    assert all(v <= 5 for v in rows.values()), (where, "row overflow", rows)
    check_limits(view.children, where)


def check_modal(modal, where):
    assert len(modal.title) <= 45, (where, "modal title > 45", modal.title)
    assert 1 <= len(modal.children) <= 5, (where, "modal needs 1..5 inputs")
    check_limits(modal.children, where)


async def main():
    long_task = {"name": "З" * 100, "points": 100000, "description": "о" * 500, "example_url": "https://ex.com/" + "p" * 400}
    modules.set_config(G, "academy", {"enabled": True, "tasks": [long_task] + [{"name": f"T{i}", "points": i + 1} for i in range(24)],
                                      "threshold": 50})

    # главный экран и оба экрана академии собираются и укладываются в лимиты Discord
    main_e = sp.build_cfg_main_embed(guild)
    assert any(f.name == "🎓 Академия" for f in main_e.fields) and len(main_e) <= 6000
    for cat in ("academy", "academy_roles"):
        e = sp.build_cfg_category_embed(guild, cat)
        assert e.title.startswith("🎓 Академия") and len(e) <= 6000 and len(e.description) <= 4096
        check_view(sp._cfg_make_view(guild, cat), cat)
    page = sp._cfg_page_for_cat("academy")
    assert any(o.value == "academy" for o in sp.CFG_CATEGORY_PAGES[page - 1])
    check_view(sp.CfgMainView(page=page), "main page")

    # модалки и селекты панели и самого модуля
    check_modal(sp._AcademyTaskModal(Msg()), "task add")
    check_modal(sp._AcademyTaskModal(Msg(), long_task), "task edit")
    check_modal(sp._AcademyNumberModal(Msg(), 50), "threshold")
    check_modal(sp._AcademyPanelModal(Msg(), modules.get_config(G, "academy")), "panel text")
    for mode in ("edit", "delete"):
        v = ui.View(); v.add_item(sp._AcademyTaskPickSelect(ac._tasks(modules.get_config(G, "academy")), mode, Msg()))
        check_view(v, f"pick {mode}")
    check_modal(ac.ReportModal(long_task["name"]), "report")
    check_modal(ac.RejectModal(1), "reject")
    check_view(ac.TaskSelectView(ac._tasks(modules.get_config(G, "academy"))), "task select")
    check_view(ac.PanelView(), "panel")
    check_view(ac.ReviewView(123), "review")

    # правки из Discord идут через set_config (то же хранилище, что и сайт)
    modules.set_config(G, "academy", {"tasks": []})
    m = sp._AcademyTaskModal(Msg())
    m.t_name._value, m.t_points._value, m.t_desc._value, m.t_url._value = "Дроп", "5", "скрин дропа", "https://ex.com/a.png"
    i = inter(); await m.on_submit(i)
    assert modules.get_config(G, "academy")["tasks"] == [{"name": "Дроп", "points": 5, "description": "скрин дропа",
                                                          "example_url": "https://ex.com/a.png"}], i.response.sent
    dup = sp._AcademyTaskModal(Msg())
    dup.t_name._value, dup.t_points._value, dup.t_desc._value, dup.t_url._value = "Дроп", "1", "", ""
    i = inter(); await dup.on_submit(i)
    assert "уже есть" in i.response.sent[0] and len(modules.get_config(G, "academy")["tasks"]) == 1
    bad = sp._AcademyTaskModal(Msg())
    bad.t_name._value, bad.t_points._value, bad.t_desc._value, bad.t_url._value = "X", "0", "", ""
    i = inter(); await bad.on_submit(i)
    assert "Баллы" in i.response.sent[0]
    num = sp._AcademyNumberModal(Msg(), 0); num.amount._value = "-5"
    i = inter(); await num.on_submit(i)
    assert i.response.sent[0].startswith("❌") and modules.get_config(G, "academy")["threshold"] == 50
    num.amount._value = "120"; i = inter(); await num.on_submit(i)
    assert modules.get_config(G, "academy")["threshold"] == 120
    sel = sp._AcademyTaskPickSelect(ac._tasks(modules.get_config(G, "academy")), "delete", Msg())
    sel._values = ["0"]
    i = inter(); await sel.callback(i)
    assert modules.get_config(G, "academy")["tasks"] == []

asyncio.run(main())
print("academy panel tests OK")
