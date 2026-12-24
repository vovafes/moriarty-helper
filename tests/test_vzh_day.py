"""Run: venv/bin/python -m tests.test_vzh_day
!vzh shows the date the bot picked and warns the creator when the title names another day."""
import asyncio, os, tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())            # save_data() writes data.json relative to the cwd
import sys; sys.path.insert(0, str(ROOT))

import main  # noqa  (registers legacy modules)
import legacy.state as st
from legacy import events, timers
from legacy.helpers import event_when, next_vzh_datetime, vzh_day_warning as warn

MON, TUE, SUN = datetime(2026, 12, 14, 18, 30), datetime(2026, 12, 15, 18, 30), datetime(2026, 12, 13, 18, 30)

assert event_when({"event_time": "18:30", "event_datetime": TUE.isoformat()}) == "Вт 15.12, 18:30 МСК"
assert event_when({"event_time": "19:00", "event_datetime": None}) == "19:00" and event_when({}) is None

# real titles from the server: matching, typos, no day at all
for title, target in (("ВЗХ Вторник", TUE), ("ВЗХ Вторик", TUE), ("ВЗХ общее ВС", SUN), ("13.12 ОБЩЕЕ ВЗХ", SUN), ("ВЗХ", MON),
                      ("Второй сбор, средний состав", MON), ("ВЗХ в 19.10", MON), ("ВЗХ вт/чт", TUE), ("ВЗХ 18.30", MON)):
    assert warn(title, target, "mafia") is None, title
for title, target in (("ВЗХ Вторник", MON), ("12.12 ВЗХ СУБОТА", SUN), ("ВЗХ 12.12", SUN), ("взх чт", MON), ("ВЗХ среда", MON)):
    assert warn(title, target, "banda"), title
assert warn("ВЗХ 01.01", datetime(2026, 12, 30, 18, 30), "banda") and warn("ВЗХ 01.01", datetime(2027, 1, 1, 18, 30), "banda") is None
text = warn("ВЗХ Вторник", MON, "banda")
assert "Пн 14.12, 18:30 МСК" in text and "Банды (Пн+Ср+Пт+Вс)" in text and "/панель_настройки" in text
text = warn("ВЗХ суббота", datetime(2026, 12, 17, 18, 30), "mafia")      # right faction, but Thursday is nearer
assert "ближайший" in text and "/панель_настройки" not in text


class Msg:
    _n = 1000
    def __init__(self): Msg._n += 1; self.id = Msg._n; self.attachments = []
    async def edit(self, **kw): self.edited = kw
    async def create_thread(self, **kw): return Chan()
    async def delete(self): pass
class Chan:
    id = 5
    def __init__(self): self.sent = []
    async def send(self, content=None, **kw): self.sent.append((content, kw)); return Msg()

NOW = datetime(2026, 12, 14, 2, 21)      # the reported case: created on Monday night for Tuesday
events.now_msk = lambda: NOW
events.can_run_event = lambda ctx, t: True

async def create(faction, title):
    st.event_lists.clear(); st.vzh_schedule_settings[1] = faction
    ch = Chan(); guild = NS(id=1, name="G", get_role=lambda i: None)
    ctx = NS(guild=guild, channel=ch, message=Msg(), author=NS(id=7, mention="<@7>"), send=ch.send)
    await events.взх_cmd.callback(ctx, args=f"18:30 20 {title}")
    (ev,) = st.event_lists.values()
    return ch.sent, ev

async def main_():
    sent, ev = await create("banda", "ВЗХ Вторник")
    assert ev["event_datetime"] == MON.isoformat() and "Пн 14.12, 18:30 МСК" in sent[0][1]["embed"].description
    assert len(sent) == 2 and sent[1][0].startswith("<@7> ⚠️") and sent[1][1]["delete_after"]

    sent, ev = await create("mafia", "ВЗХ Вторник")
    assert ev["event_datetime"] == TUE.isoformat() and "Вт 15.12, 18:30 МСК" in sent[0][1]["embed"].description
    assert len(sent) == 1                                                   # everything is right: no warning

    # reminder: silent on Monday 18:00, sent on Tuesday 18:00 with the date in it
    dms = []
    async def dm(**kw): dms.append(kw["embed"].description)
    async def fetch_user(uid): return NS(send=dm)
    timers.bot = NS(fetch_user=fetch_user); ev["slots"][1] = 7
    timers.now_msk = lambda: datetime(2026, 12, 14, 18, 0)
    await timers.vzh_reminder_loop.coro(); assert dms == []
    timers.now_msk = lambda: datetime(2026, 12, 15, 18, 0)
    await timers.vzh_reminder_loop.coro(); assert len(dms) == 1 and "Вт 15.12, 18:30 МСК" in dms[0]

asyncio.run(main_())
print("vzh day tests OK")
