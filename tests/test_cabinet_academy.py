"""Run: venv/bin/python -m tests.test_cabinet_academy   (кнопка «Баллы академии» в личном кабинете)"""
import asyncio, os, tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())            # legacy state must never touch the real data.json
import sys; sys.path.insert(0, str(ROOT))

from core import db, modules
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")
import legacy.state as st
from legacy.cabinet import PersonalCabinetView
from modules import academy as ac

G = 1
class Role(NS):
    __hash__ = lambda s: hash(s.id)
class Member:
    def __init__(self, uid, roles=()):
        self.id, self.roles = uid, list(roles)
        self.guild = NS(id=G); self.guild_permissions = NS(administrator=False)

st.roster_settings[G] = {"academy_role_id": 10}
cadet, nobody = Member(1, [Role(id=10)]), Member(2)


def inter(user):
    out = []
    async def send_message(text=None, **kw): out.append(kw if text is None else text)
    return NS(guild_id=G, user=user, response=NS(send_message=send_message)), out


async def main():
    st.roster_settings[G] = {"academy_role_id": 10}   # общий state: другие тесты могли его поменять
    modules.set_config(G, "academy", {"enabled": False}); ac.reset_all(G)
    view = PersonalCabinetView()
    btn = next(c for c in view.children if c.custom_id == "cabinet_academy")
    assert btn.row == 1 and len([c for c in view.children if c.row == 1]) == 3

    i, out = inter(cadet); await btn.callback(i); assert "выключена" in out[-1]
    modules.set_config(G, "academy", {"enabled": True})
    i, out = inter(nobody); await btn.callback(i); assert "только для участников академии" in out[-1]
    ac.add_points(G, 1, 7)
    i, out = inter(cadet); await btn.callback(i)
    assert out[-1]["ephemeral"] and "**Баллы академии:** 7" in out[-1]["embed"].description

asyncio.run(main())
print("cabinet academy tests OK")
