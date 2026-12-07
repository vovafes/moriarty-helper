"""Run: venv/bin/python -m tests.test_dave_fix   (DAVE backport on a fake davey session)"""
import asyncio, struct
from types import SimpleNamespace as NS

import davey
import discord
from core import dave_fix
from discord import voice_client as vcm, voice_state as vsm
from discord.gateway import DiscordVoiceWebSocket as WS

assert dave_fix.apply() and dave_fix.APPLIED
assert dave_fix.apply()                                          # idempotent
VCS = vsm.VoiceConnectionState

# real davey session: fresh one is not ready (that is the bug's starting point)
real = davey.DaveSession(1, 111, 222)
assert real.ready is False and hasattr(real, "prepare_transition")


class FakeSession:
    def __init__(self):
        self.calls, self.ready, self.can_encrypt, self.protocol_version = [], False, False, 1
    def prepare_transition(self, tid, ver): self.calls.append(("prepare", tid, ver))
    def execute_transition(self, tid):
        self.calls.append(("execute", tid)); self.ready = self.can_encrypt = True; return True
    def process_welcome(self, data, ids): self.calls.append(("welcome", sorted(ids)))
    def process_commit(self, data): self.calls.append(("commit",)); return True
    def set_passthrough_mode(self, on, expiry=None): self.calls.append(("passthrough", on))


async def main():
    sess = FakeSession()
    state = NS(dave_session=sess, dave_protocol_version=1, dave_downgraded=False, dave_pending_transitions={},
               connected_user_ids={5, 6}, user=NS(id=111))
    state._execute_transition = lambda tid: VCS._execute_transition(state, tid)
    async def recover(tid): raise AssertionError("recover should not be called")
    state._recover_from_invalid_commit = recover
    ready_sent = []
    async def send_ready(tid): ready_sent.append(tid)
    ws = NS(_connection=state, send_transition_ready=send_ready, seq_ack=0,
            MLS_WELCOME=WS.MLS_WELCOME, MLS_EXTERNAL_SENDER=WS.MLS_EXTERNAL_SENDER,
            MLS_PROPOSALS=WS.MLS_PROPOSALS, MLS_ANNOUNCE_COMMIT_TRANSITION=WS.MLS_ANNOUNCE_COMMIT_TRANSITION)

    # welcome (transition 7): prepared in davey, acked, roster includes ourselves
    msg = struct.pack(">HBH", 1, WS.MLS_WELCOME, 7) + b"welcome"
    await WS.received_binary_message(ws, msg)
    assert ("welcome", [5, 6, 111]) in sess.calls and ("prepare", 7, 1) in sess.calls and ready_sent == [7]
    assert not VCS.can_encrypt.fget(state)                        # not executed yet -> no key
    # execute transition 7: the step 2.7.1 never passed to davey
    await VCS._execute_transition(state, 7)
    assert ("execute", 7) in sess.calls and 7 not in state.dave_pending_transitions
    assert VCS.can_encrypt.fget(state)

    # frames are dropped (not sent in the clear) while the session has no key yet
    sess.can_encrypt = False
    state.can_encrypt = True                                     # property on the real class
    client = NS(_connection=state)
    assert vcm.VoiceClient._get_voice_packet(client, b"x") is None

asyncio.run(main())
print("dave_fix tests OK")
