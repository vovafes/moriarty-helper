"""Run: venv/bin/python -m tests.test_vzh_reminder   (ВЗХ-напоминание уходит один раз на человека)"""
import asyncio, os, tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())            # legacy state must never touch the real data.json
import sys; sys.path.insert(0, str(ROOT))

from core import db
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")
import legacy.timers as tm
import legacy.state as st

sent = []
class User:
    def __init__(self, uid): self.uid = uid
    async def send(self, **kw): await asyncio.sleep(0); sent.append(self.uid)
async def fetch_user(uid): return User(uid)
tm.bot = NS(fetch_user=fetch_user)

NOW = datetime(2026, 1, 1, 20, 0)
tm.now_msk = lambda: NOW
st.event_lists.clear()
st.event_lists[100] = {"cmd": "vzh", "title": "ВЗХ", "event_time": "20:20", "closed": False, "reminded": False,
                       "event_datetime": (NOW + timedelta(minutes=20)).isoformat(),
                       "slots": {1: 7, 2: 7, 3: 8, 4: None, 5: 7}, "reserve": []}   # 7 занял три слота


async def main():
    # два одновременных прохода (как при двух экземплярах цикла) + ещё один после
    await asyncio.gather(tm.vzh_reminder_loop.coro(), tm.vzh_reminder_loop.coro())
    await tm.vzh_reminder_loop.coro()
    assert sorted(sent) == [7, 8], sent                                  # по одному письму на человека
    assert st.event_lists[100]["reminded"] is True and st.event_lists[100]["reminded_users"] == [7, 8]

    # уже получившие пропускаются, даже если флаг сняли
    sent.clear(); st.event_lists[100]["reminded"] = False
    st.event_lists[100]["slots"][6] = 9
    await tm.vzh_reminder_loop.coro()
    assert sent == [9]

    # событие уже началось -> не шлём
    sent.clear(); ev = st.event_lists[100]
    ev.update(reminded=False, reminded_users=[], event_datetime=(NOW - timedelta(minutes=1)).isoformat())
    await tm.vzh_reminder_loop.coro()
    assert sent == [] and ev["reminded"] is False

    # повторный load_data (повторный on_ready) не затирает уже загруженные сборы
    ev.update(event_datetime=(NOW + timedelta(minutes=20)).isoformat(), reminded=True)
    st.save_data(); ev["reminded_users"] = [7]; ev["marker"] = 1
    st.load_data()
    assert st.event_lists[100]["marker"] == 1

asyncio.run(main())
print("vzh reminder tests OK")
