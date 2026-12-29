"""Run: venv/bin/python -m tests.test_vzp_banner   (no network, nothing is sent)"""
import asyncio, copy, io, json, tempfile, time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

from PIL import Image

from core import db
db.DB_PATH = Path(tempfile.mkdtemp()) / "t.sqlite"
from core import modules, vzp_card, vzp_site
from modules import vzp_banner as vb
db.init()

G, CH = 1, 77
NOW = datetime.now(vzp_site.MSK)
OURS = {"diamond": "DIAMOND", "moriarty": "M O R I A R T Y"}[vb.THEME]
OTHER = "M O R I A R T Y" if vb.THEME == "diamond" else "DIAMOND"


def player(name, k, dmg):
    return {"name": name, "kills": k, "deaths": 1, "damage": dmg, "hit": "20%", "hs": "—", "mvp": False}


def row(i, atk, dfn, server="Murrieta", ago=5):
    return {"id": f"{i:08d}-x", "url": f"https://vzp-gta5rp.com/vzp/{i}", "server": server, "point": "Horny's", "map": "Мясо", "size": "S",
            "attack": atk, "defense": dfn, "winner": "attack", "started": NOW - timedelta(minutes=ago), "duration_min": 3}


def detail(n=2, atk_won=True):
    return {"kills_attack": 5, "kills_defense": 2, "damage_attack": 1500, "damage_defense": 900, "hs_attack": "7%", "hs_defense": "9%",
            "attacker_won": atk_won, "map_label": "Мясо · малая", "format": "5 на 5", "mvp": {"name": "A0", "kills": 3, "damage": 700},
            "players_attack": [player(f"A{i}", 3 if i == 0 else 0, 700 - i) for i in range(n)],
            "players_defense": [player(f"D{i}", 0 if i == 0 else 1, 900 - i) for i in range(n)]}


# filter: our family on Murrieta only, after switching on, not too old
t = NOW.timestamp()
ok = lambda r, since=t - 3600: vb.wanted(r, since, t)
assert ok(row(1, OURS, "X")) and ok(row(1, "X", OURS)) and ok(row(1, OURS.lower().replace(" ", ""), "X"))
assert not ok(row(1, OTHER, "X")) and not ok(row(1, OURS + " 2", "X")) and not ok(row(1, OURS, "X", server="Mirror"))
assert not ok(row(1, OURS, "X"), since=t) and not ok(row(1, OURS, "X", ago=60 * 7), since=0)

# picture: every layout, missing rosters and scores
for n in (1, 10, 15, 16, 40):
    e = {**row(1, "X" * 60, OURS), "detail": detail(n)}; e["started"] = e["started"].isoformat()
    im = Image.open(io.BytesIO(vzp_card.render(vb.THEME, e, "defense")))
    assert im.format == "PNG" and im.width == 1893 and 700 < im.height < 1700, (n, im.size)
e["detail"].update(players_attack=None, players_defense=None, mvp=None, kills_attack=None, format=None); e["duration_min"] = None
assert vzp_card.render(vb.THEME, e, "attack") and "None" not in vb.caption(e, "attack")

# caption: from our side
e = {**row(1, "Me_an*", OURS), "detail": detail()}; e["started"] = e["started"].isoformat()
c = vb.caption(e, "defense")
assert c.startswith("💀 **ПОРАЖЕНИЕ** 2:5 против **Me\\_an\\***") and "Лучший у нас: D1 — 1 убийство" in c and "HS%: 9% — 7%" in c, c
c = vb.caption({**e, "attack": OURS, "defense": "X"}, "attack")
assert c.startswith("🏆 **ПОБЕДА** 5:2 против **X**") and "MVP боя: A0 — 3 убийства, 700 урона" in c and "](<https://" in c, c


class Channel:
    def __init__(self): self.sent, self.fail = [], 0
    async def send(self, **kw):
        if self.fail: self.fail -= 1; raise RuntimeError("no")
        self.sent.append(kw)


ch = Channel()
guild = NS(id=G, get_channel=lambda i: ch if i == CH else None)
bot = NS(guilds=[guild])
pages, details, asked = {1: []}, {}, []


async def fake_list(_, page=1): asked.append(page); return pages.get(page) or pages[1]
async def fake_event(_, i): return details.get(i)
async def nosleep(*_): pass
vzp_site.fetch_finished, vzp_site.fetch_event = fake_list, fake_event
vb.asyncio = NS(sleep=nosleep, to_thread=asyncio.to_thread)


async def main():
    cog = vb.VzpBanner(bot)
    assert cog._active() == []                                        # off by default
    modules.set_config(G, "vzp_banner", {"enabled": True, "channel": CH})
    since = lambda s: db.execute("UPDATE vzp_banner_state SET since=?, last_poll=? WHERE guild_id=?", (s, s, G))
    old, a, b, c2 = row(1, OURS, "X", ago=50), row(2, "X", OURS, ago=20), row(3, OURS, "Y"), row(4, OTHER, "Y")
    pages[1] = [b, c2, a, old, row(9, "P", "Q", ago=200)]
    details.update({r["id"]: detail() for r in (old, a, b, c2)})
    assert await cog.poll(cog._active()) == 0                         # nothing that ended before switching on
    since(int(t) - 30 * 60)
    assert await cog.poll(cog._active()) == 2 and asked[-1] == 1
    assert ["ПОРАЖЕНИЕ" in m["content"] for m in ch.sent] == [True, False]     # in the order they ended
    assert await cog.poll(cog._active()) == 0 and len(ch.sent) == 2   # never twice
    assert await vb.VzpBanner(bot).poll(cog._active()) == 0           # not after a restart either

    # stats not there yet -> later; a failed send is retried and doesn't block the next fight
    d, f = row(5, OURS, "Z", ago=6), row(6, OURS, "W", ago=4)
    pages[1] = [f, d, row(9, "P", "Q", ago=200)]; details[f["id"]] = detail()
    assert await cog.poll(cog._active()) == 1
    details[d["id"]] = detail(); ch.fail = 1
    assert await cog.poll(cog._active()) == 0 and "RuntimeError" in cog.last_error
    assert await cog.poll(cog._active()) == 1 and len(ch.sent) == 4

    # only wins; roles are pinged, nobody else; caption off
    modules.set_config(G, "vzp_banner", {"results": "win", "caption": False, "mention_roles": [5]})
    g, h = row(7, "X", OURS, ago=6), row(8, OURS, "@everyone")
    pages[1] = [h, g, row(9, "P", "Q", ago=200)]; details.update({g["id"]: detail(), h["id"]: detail()})
    assert await cog.poll(cog._active()) == 1
    m = ch.sent[-1]
    assert m["content"] == "<@&5>" and m["allowed_mentions"].everyone is False and [r.id for r in m["allowed_mentions"].roles] == [5]
    got = {r["fight"]: r["status"] for r in vb._recent(guild)}
    assert got[f"{OURS} vs @everyone · Horny's"] == "победа, отправлено"
    assert db.query("SELECT status FROM vzp_banner_seen WHERE event_id=?", (g["id"],))[0]["status"] == "поражение, не публикуется"

    # a long pause reads further pages; switching off drops the mark
    since(int(t) - 5 * 3600); asked.clear()
    pages[1], pages[2] = [row(20, "P", "Q")], [row(21, "P", "Q", ago=60 * 9)]
    await cog.poll(cog._active()); assert asked == [1, 2], asked
    modules.set_config(G, "vzp_banner", {"enabled": False})
    assert vb._status(guild)[0]["value"] == "выключено"

    # refused by the site -> long pause
    modules.set_config(G, "vzp_banner", {"enabled": True})
    async def blocked(*_): raise vzp_site.VzpBlocked("HTTP 403")
    vzp_site.fetch_finished = blocked
    await vb.VzpBanner.loop.coro(cog)
    assert cog.next_poll > time.time() + vb.BLOCK_PAUSE - 5 and "отказал" in cog.last_error

asyncio.run(main())
print("test_vzp_banner: OK")
