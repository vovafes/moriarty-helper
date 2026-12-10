"""Run: .venv/bin/python -m tests.test_cleanup_leftovers

Things that must disappear together with what they belong to:
* the "Обзвон" voice channel of a recruitment ticket, on every way a ticket closes;
* the control panel message of a private voice room, on every way the room goes away.
Runs in a temp working dir so save_data() never touches the real data.json."""
import asyncio, os, tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())            # legacy save_data() writes data.json relative to the cwd
import sys; sys.path.insert(0, str(ROOT))

import discord
from core import db
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")
import main  # noqa  (registers the legacy modules exactly as the bot does)
import legacy.core_events as ce
import legacy.private_vc as pv
import legacy.state as st
import legacy.tickets as tk

G, TICKET, VOICE, SHARED, PANEL_CH, ROOM, OTHER_ROOM = 1, 100, 200, 300, 400, 500, 600


def http_error(cls, status):
    return cls(NS(status=status, reason="test"), "test")


class FakeVoice(discord.VoiceChannel):
    def __init__(self, cid, fail=None, members=()):
        self.id, self.fail, self.deleted, self._members = cid, fail, False, list(members)
        self.user_limit = 10                  # build_private_vc_embed reads it
    @property
    def members(self): return self._members
    async def delete(self, reason=None):
        if self.fail:
            raise self.fail
        self.deleted = True
    def __eq__(self, other): return getattr(other, "id", None) == self.id
    def __hash__(self): return hash(self.id)


class FakeText:
    def __init__(self, cid, fail=None):
        self.id, self.fail, self.deleted, self.sent, self.partial_deleted = cid, fail, False, [], []
        self.name = f"ticket-{cid}"
    async def delete(self, reason=None): self.deleted = True
    async def send(self, *a, **kw):
        msg = FakeMsg(self, 9000 + len(self.sent)); self.sent.append(msg); return msg
    async def fetch_message(self, mid):
        # what the old code did; needs "Read Message History", which the bot often lacks there
        raise http_error(discord.Forbidden, 403)
    def get_partial_message(self, mid):
        ch = self
        class P:
            async def delete(self_inner):
                if ch.fail:
                    raise ch.fail
                ch.partial_deleted.append(mid)
        return P()


class FakeMsg:
    def __init__(self, channel, mid):
        self.channel, self.id, self.deleted = channel, mid, False
    async def delete(self):
        self.deleted = True
        self.channel.partial_deleted.append(self.id)


class H(NS):
    """Hashable namespace: members/roles are used as permission-overwrite keys."""
    __hash__ = object.__hash__


class FakeGuild:
    def __init__(self, *channels):
        self.id, self.unavailable, self.channels = G, False, {c.id: c for c in channels}
        self.me = H(id=999)
        self.default_role = H(id=G)
    def get_channel(self, cid): return self.channels.get(cid)
    async def fetch_channel(self, cid):
        if cid in self.channels:
            return self.channels[cid]
        raise http_error(discord.NotFound, 404)


def reset():
    st.ticket_voice_channels.clear(); st.private_vcs.clear(); st.interview_channels.clear()
    st.private_vc_settings.clear()


async def fast_sleep(_): pass
tk.asyncio = NS(sleep=fast_sleep)      # the reject path waits 10 s before closing
tk.is_ticket_manager = lambda i: True


def review_interaction(guild, channel):
    embed = discord.Embed(title="x"); embed.set_footer(text="MORIARTY • 77")
    message = NS(embeds=[embed], edit=_noop)
    async def no_user(_): raise http_error(discord.NotFound, 404)
    async def send(*a, **kw): pass
    async def defer(**kw): pass
    return NS(guild=guild, guild_id=G, channel=channel, message=message,
              user=NS(id=5, mention="<@5>"), client=NS(fetch_user=no_user, get_channel=lambda _: None),
              response=NS(send_message=send, defer=defer), followup=NS(send=send))


async def _noop(*a, **kw): pass


async def tickets():
    # 1. reject: the voice channel goes with the ticket
    reset()
    vc, ticket = FakeVoice(VOICE), FakeText(TICKET)
    guild = FakeGuild(vc, ticket)
    st.ticket_voice_channels[TICKET] = VOICE
    inter = review_interaction(guild, ticket)
    await tk.RejectModal(77, inter.message, ticket).on_submit(inter)
    assert ticket.deleted and vc.deleted, "reject left the Обзвон voice channel"
    assert TICKET not in st.ticket_voice_channels

    # 2. approve: the interview is over, the voice channel goes
    reset()
    vc, ticket = FakeVoice(VOICE), FakeText(TICKET)
    guild = FakeGuild(vc, ticket)
    st.ticket_voice_channels[TICKET] = VOICE
    view = tk.ApplicationReviewView(77)
    await view.approve.callback(review_interaction(guild, ticket))
    assert vc.deleted, "approve left the Обзвон voice channel"
    assert TICKET not in st.ticket_voice_channels

    # 3. "Удалить канал" button after approval
    reset()
    vc, ticket = FakeVoice(VOICE), FakeText(TICKET)
    guild = FakeGuild(vc, ticket)
    st.ticket_voice_channels[TICKET] = VOICE
    await tk.PostCloseView().delete_channel.callback(review_interaction(guild, ticket))
    assert vc.deleted and ticket.deleted

    # 4. ticket channel deleted by hand, past every button
    reset()
    vc = FakeVoice(VOICE); guild = FakeGuild(vc)
    st.ticket_voice_channels[TICKET] = VOICE
    await tk._ticket_channel_deleted(NS(id=TICKET, guild=guild))
    assert vc.deleted and TICKET not in st.ticket_voice_channels

    # 5. voice already gone / no permission: the ticket still closes, nothing raises
    for err in (http_error(discord.NotFound, 404), http_error(discord.Forbidden, 403)):
        reset()
        vc, ticket = FakeVoice(VOICE, fail=err), FakeText(TICKET)
        guild = FakeGuild(vc, ticket)
        st.ticket_voice_channels[TICKET] = VOICE
        inter = review_interaction(guild, ticket)
        await tk.RejectModal(77, inter.message, ticket).on_submit(inter)
        assert ticket.deleted and TICKET not in st.ticket_voice_channels
    reset()                                  # not even in the cache: fetch -> NotFound -> fine
    await tk._delete_ticket_call_voice(FakeGuild(), TICKET)
    st.ticket_voice_channels[TICKET] = VOICE
    await tk._delete_ticket_call_voice(FakeGuild(), TICKET)
    assert TICKET not in st.ticket_voice_channels

    # 6. the shared interview channel (/канал_обзвона) is never deleted, even if an old binding points at it
    reset()
    shared = FakeVoice(SHARED); guild = FakeGuild(shared)
    st.interview_channels[G] = SHARED
    st.ticket_voice_channels[TICKET] = SHARED
    await tk._delete_ticket_call_voice(guild, TICKET)
    assert not shared.deleted and TICKET not in st.ticket_voice_channels

    # 7. startup sweep: ticket gone -> its voice goes; ticket alive -> untouched
    reset()
    orphan, alive_vc, alive_ticket = FakeVoice(VOICE), FakeVoice(VOICE + 1), FakeText(TICKET + 1)
    guild = FakeGuild(orphan, alive_vc, alive_ticket)
    st.ticket_voice_channels.update({TICKET: VOICE, TICKET + 1: VOICE + 1})
    async def fetch_channel(cid): return await guild.fetch_channel(cid)
    await tk.sweep_ticket_call_voices(NS(guilds=[guild], fetch_channel=fetch_channel))
    assert orphan.deleted and not alive_vc.deleted
    assert st.ticket_voice_channels == {TICKET + 1: VOICE + 1}

    # 8. the binding survives a restart
    st.save_data(); st.ticket_voice_channels.clear(); st.load_data()
    assert st.ticket_voice_channels == {TICKET + 1: VOICE + 1}


def member_in(guild, mid=7):
    return H(id=mid, bot=False, guild=guild, display_name="Вова", mention=f"<@{mid}>")


async def private_rooms():
    ce.bot._connection.user = NS(id=999)     # on_voice_state_update compares against the bot's own id

    def setup(room_fail=None, panel_fail=None, members=()):
        reset()
        room, panel = FakeVoice(ROOM, fail=room_fail, members=members), FakeText(PANEL_CH, fail=panel_fail)
        guild = FakeGuild(room, panel)
        st.private_vc_settings[G] = {"create_channel_id": 1, "category_id": 2, "panel_channel_id": PANEL_CH}
        st.private_vcs[ROOM] = {"owner_id": 7, "guild_id": G, "panel_msg_id": 4242, "panel_channel_id": PANEL_CH}
        return guild, room, panel

    # 1. owner disconnects -> room and its panel go (fetch_message would be Forbidden: must not be needed)
    guild, room, panel = setup()
    await ce.on_voice_state_update(member_in(guild), NS(channel=room), NS(channel=None))
    assert room.deleted and panel.partial_deleted == [4242], "panel message left behind on disconnect"
    assert ROOM not in st.private_vcs

    # 2. owner moved out into another channel -> same
    guild, room, panel = setup()
    await ce.on_voice_state_update(member_in(guild), NS(channel=room), NS(channel=FakeVoice(OTHER_ROOM)))
    assert room.deleted and panel.partial_deleted == [4242], "panel message left behind on move"

    # 3. someone is still inside -> nothing goes
    guild, room, panel = setup(members=[member_in(None, 8)])
    await ce.on_voice_state_update(member_in(guild), NS(channel=room), NS(channel=None))
    assert not room.deleted and not panel.partial_deleted and ROOM in st.private_vcs

    # 4. panel already gone / no permission: room cleanup completes, nothing raises
    for err in (http_error(discord.NotFound, 404), http_error(discord.Forbidden, 403)):
        guild, room, panel = setup(panel_fail=err)
        await ce.on_voice_state_update(member_in(guild), NS(channel=room), NS(channel=None))
        assert room.deleted and ROOM not in st.private_vcs

    # 5. room already deleted -> the panel is still removed
    guild, room, panel = setup(room_fail=http_error(discord.NotFound, 404))
    assert await pv.cleanup_private_vc(guild, ROOM)
    assert panel.partial_deleted == [4242] and ROOM not in st.private_vcs

    # 6. room cannot be deleted (Forbidden) -> it lives on, so its panel stays usable and it's retried later
    guild, room, panel = setup(room_fail=http_error(discord.Forbidden, 403))
    assert not await pv.cleanup_private_vc(guild, ROOM)
    assert not panel.partial_deleted and ROOM in st.private_vcs

    # 7. room deleted by hand (owner/admin) -> panel goes too
    guild, room, panel = setup()
    del guild.channels[ROOM]
    await pv._private_vc_deleted(NS(id=ROOM, guild=guild))
    assert panel.partial_deleted == [4242] and ROOM not in st.private_vcs

    # 8. startup sweep: empty room -> room + panel go; occupied room stays
    guild, room, panel = setup()
    busy = FakeVoice(OTHER_ROOM, members=[member_in(None, 8)]); guild.channels[OTHER_ROOM] = busy
    st.private_vcs[OTHER_ROOM] = {"owner_id": 8, "guild_id": G, "panel_msg_id": 4343, "panel_channel_id": PANEL_CH}
    await pv.sweep_private_vcs(NS(get_guild=lambda gid: guild if gid == G else None))
    assert room.deleted and panel.partial_deleted == [4242]
    assert not busy.deleted and list(st.private_vcs) == [OTHER_ROOM]

    # 9. rooms survive a restart (otherwise neither room nor panel would ever be cleaned up)
    st.save_data(); st.private_vcs.clear(); st.load_data()
    assert list(st.private_vcs) == [OTHER_ROOM] and st.private_vcs[OTHER_ROOM]["panel_msg_id"] == 4343

    # 10. owner leaves while the panel is still being posted -> the late panel is deleted, not orphaned
    reset()
    trigger, panel = FakeVoice(1), FakeText(PANEL_CH)
    st.private_vc_settings[G] = {"create_channel_id": 1, "category_id": 2, "panel_channel_id": PANEL_CH}
    created = {}
    class Guild(FakeGuild):
        async def create_voice_channel(self, **kw):
            created["room"] = r = FakeVoice(ROOM); self.channels[ROOM] = r; return r
    guild = Guild(trigger, panel)
    member = member_in(guild)
    async def move_to(ch): pass
    member.move_to = move_to
    real_send = panel.send
    async def slow_send(*a, **kw):
        # the owner disconnects right now, before send() returns
        await ce.on_voice_state_update(member, NS(channel=created["room"]), NS(channel=None))
        return await real_send(*a, **kw)
    panel.send = slow_send
    await ce.on_voice_state_update(member, NS(channel=None), NS(channel=trigger))
    assert created["room"].deleted and ROOM not in st.private_vcs
    assert panel.sent and panel.sent[0].deleted, "panel posted after the room was gone was left behind"


async def main_():
    await tickets()
    await private_rooms()


asyncio.run(main_())
print("cleanup leftovers tests OK")
