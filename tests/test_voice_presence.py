"""Run: venv/bin/python -m tests.test_voice_presence"""
import asyncio, os, tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())
import sys; sys.path.insert(0, str(ROOT))

import discord
from core import db, voice_hold
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")
import legacy.timers as tm
from legacy.state import voice_presence_settings

G, HOME, OTHER = 1, 10, 20


class FakeChannel(discord.VoiceChannel):
    def __init__(self, cid):
        self.id, self.connects = cid, []
    async def connect(self, **kw):
        self.connects.append(kw)
        return FakeVC(self)


class FakeVC:
    def __init__(self, channel, connected=True, playing=False):
        self.channel, self.connected, self.playing, self.moves, self.disconnected = channel, connected, playing, [], False
    def is_connected(self): return self.connected
    def is_playing(self): return self.playing
    def is_paused(self): return False
    async def move_to(self, ch): self.moves.append(ch.id); self.channel = ch
    async def disconnect(self, force=False): self.disconnected = True


home, other = FakeChannel(HOME), FakeChannel(OTHER)
guild = NS(id=G, voice_client=None, get_channel=lambda cid: {HOME: home, OTHER: other}.get(cid))
voice_presence_settings[G] = {"channel_id": HOME, "enabled": True}


async def main():
    clock = [1000.0]
    tm.time.monotonic = lambda: clock[0]

    # not connected at all -> connects, unmuted (so music can play) and deafened
    await tm._voice_presence_ensure(guild)
    assert home.connects == [{"self_mute": False, "self_deaf": True, "reconnect": True, "timeout": 20}]

    # dragged into another channel -> moved back home
    guild.voice_client = vc = FakeVC(other)
    await tm._voice_presence_ensure(guild)
    assert vc.moves == [HOME]

    # ...but not while music holds the connection or something is playing
    vc.channel = other
    voice_hold.hold(G)
    await tm._voice_presence_ensure(guild)
    voice_hold.release(G)
    vc.playing = True
    await tm._voice_presence_ensure(guild)
    assert vc.moves == [HOME]
    vc.playing = False

    # client mid-reconnect: left alone during the grace period, replaced after it
    home.connects.clear()
    guild.voice_client = dead = FakeVC(home, connected=False)
    await tm._voice_presence_ensure(guild)
    assert not dead.disconnected and home.connects == []
    clock[0] += tm._VOICE_DEAD_GRACE + 1
    await tm._voice_presence_ensure(guild)
    assert dead.disconnected and len(home.connects) == 1

    # disabled -> nothing happens
    voice_presence_settings[G]["enabled"] = False
    guild.voice_client = None
    home.connects.clear()
    await tm._voice_presence_ensure(guild)
    assert home.connects == []


asyncio.run(main())
print("voice presence tests OK")
