"""
Backport of discord.py PR #10548 ("Update davey to 0.2.0 + voice-related fixes") onto
the pinned discord.py 2.7.1.

Symptom without it: the bot is in voice, the player sends frames, nothing is heard.
In 2.7.1 DAVE (Discord's E2EE for voice) transitions are acknowledged but never
applied to the davey session (discord.py issue #10557), so dave_session.ready stays
False and every frame goes out unencrypted; clients in an E2EE call drop those
frames silently. !musicdebug on the server showed exactly that:
dave_version 1, dave_ready False, can_encrypt False, frames_sent 421.

The PR targets discord.py master (which also moves PyNaCl to 1.6 and more), so the
bot keeps 2.7.1 and gets only these changes, plus davey 0.2.0, whose transition
API (prepare_transition / execute_transition) they need. Applied only to exactly
discord.py 2.7.1 + davey >= 0.2; remove this file once a discord.py release
contains the PR.
"""

import logging
import struct

import discord

_log = logging.getLogger("discord.dave_fix")
APPLIED = False


def apply() -> bool:
    global APPLIED
    if APPLIED:
        return True
    try:
        import davey
    except ImportError:
        print("WARNING: dave_fix: davey не установлен — голос с E2EE работать не будет")
        return False
    if discord.__version__ != "2.7.1" or not hasattr(davey.DaveSession, "prepare_transition"):
        print(f"WARNING: dave_fix: не применён (discord.py {discord.__version__}, davey без prepare_transition). "
              "Проверьте, что в этой версии discord.py уже есть PR #10548.")
        return False

    from discord import voice_client as vcm, voice_state as vsm
    from discord.gateway import DiscordVoiceWebSocket as WS
    VCS = vsm.VoiceConnectionState

    # ── VoiceConnectionState ────────────────────────────────────────────────
    orig_init = VCS.__init__

    def __init__(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.connected_user_ids = set()

    def can_encrypt(self) -> bool:
        return (
            self.dave_protocol_version != 0
            and not self.dave_downgraded
            and self.dave_session is not None
            and self.dave_session.ready
        )

    async def reinit_dave_session(self) -> None:
        self.dave_pending_transitions.clear()
        if self.dave_protocol_version > 0:
            session = self.dave_session
            if session is not None:
                session.reinit(self.dave_protocol_version, self.user.id, self.voice_client.channel.id)
            else:
                session = davey.DaveSession(self.dave_protocol_version, self.user.id, self.voice_client.channel.id)
                self.dave_session = session
            # When upgrading, unencrypted packets are still sent until the transition is executed
            if self.dave_downgraded:
                session.set_passthrough_mode(True)
            await self.voice_client.ws.send_binary(WS.MLS_KEY_PACKAGE, session.get_serialized_key_package())
        elif self.dave_session:
            self.dave_session.reset()
            self.dave_session.set_passthrough_mode(True)

    async def _execute_transition(self, transition_id: int) -> None:
        if transition_id not in self.dave_pending_transitions:
            _log.warning("Received execute transition, but we don't have a pending transition for id %d", transition_id)
            return
        # ID 0 already gets executed by davey
        if self.dave_session and transition_id != 0:
            try:
                if not self.dave_session.execute_transition(transition_id):
                    self.dave_pending_transitions.pop(transition_id, None)
                    _log.warning("Failed to execute DAVE transition id %d: davey did not execute it", transition_id)
                    return
            except Exception:
                self.dave_pending_transitions.pop(transition_id, None)
                _log.exception("Failed to execute DAVE transition id %d", transition_id)
                return
        old_version = self.dave_protocol_version
        self.dave_protocol_version = self.dave_pending_transitions.pop(transition_id)
        if old_version != self.dave_protocol_version and self.dave_protocol_version == 0:
            self.dave_downgraded = True
        elif transition_id > 0 and self.dave_downgraded:
            self.dave_downgraded = False
            if self.dave_session:
                self.dave_session.set_passthrough_mode(False, 10)

    orig_connect_ws = VCS._connect_websocket

    async def _connect_websocket(self, resume: bool):
        if not resume:
            self.connected_user_ids.clear()
        return await orig_connect_ws(self, resume)

    VCS.__init__ = __init__
    VCS.can_encrypt = property(can_encrypt)
    VCS.reinit_dave_session = reinit_dave_session
    VCS._execute_transition = _execute_transition
    VCS._connect_websocket = _connect_websocket

    # ── DiscordVoiceWebSocket ───────────────────────────────────────────────
    orig_received = WS.received_message

    async def received_message(self, msg):
        op, data = msg["op"], msg["d"]
        state = self._connection
        if op == self.SESSION_DESCRIPTION:
            state.dave_downgraded = data["dave_protocol_version"] == 0   # before reinit_dave_session runs
        elif op == self.CLIENTS_CONNECT:
            state.connected_user_ids.update(int(u) for u in data["user_ids"])
        elif op == self.CLIENT_DISCONNECT:
            state.connected_user_ids.discard(int(data["user_id"]))
        elif op == self.DAVE_PREPARE_TRANSITION and state.dave_session:
            self.seq_ack = msg.get("seq", self.seq_ack)
            state.dave_pending_transitions[data["transition_id"]] = data["protocol_version"]
            try:
                state.dave_session.prepare_transition(data["transition_id"], data["protocol_version"])
            except Exception:
                _log.exception("Failed to prepare DAVE transition id %d", data["transition_id"])
            if data["protocol_version"] == 0:
                state.dave_session.set_passthrough_mode(True)
            if data["transition_id"] == 0:
                await state._execute_transition(data["transition_id"])
            else:
                await self.send_transition_ready(data["transition_id"])
            await self._hook(self, msg)
            return
        await orig_received(self, msg)

    async def received_binary_message(self, msg: bytes) -> None:
        self.seq_ack = struct.unpack_from(">H", msg, 0)[0]
        op = msg[2]
        state = self._connection
        if state.dave_session is None:
            return
        if op == self.MLS_EXTERNAL_SENDER:
            state.dave_session.set_external_sender(msg[3:])
        elif op == self.MLS_PROPOSALS:
            optype = msg[3]
            result = state.dave_session.process_proposals(
                davey.ProposalsOperationType.append if optype == 0 else davey.ProposalsOperationType.revoke,
                msg[4:],
                [*state.connected_user_ids, state.user.id],
            )
            if isinstance(result, davey.CommitWelcome):
                await self.send_binary(WS.MLS_COMMIT_WELCOME,
                                       result.commit + result.welcome if result.welcome else result.commit)
        elif op == self.MLS_ANNOUNCE_COMMIT_TRANSITION:
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            try:
                if not state.dave_session.process_commit(msg[5:]):
                    return
                state.dave_session.prepare_transition(transition_id, state.dave_session.protocol_version)
                if transition_id != 0:
                    state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                    await self.send_transition_ready(transition_id)
            except Exception:
                await state._recover_from_invalid_commit(transition_id)
        elif op == self.MLS_WELCOME:
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            try:
                # Welcome rosters include ourselves
                state.dave_session.process_welcome(msg[5:], [*state.connected_user_ids, state.user.id])
                state.dave_session.prepare_transition(transition_id, state.dave_session.protocol_version)
                if transition_id != 0:
                    state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                    await self.send_transition_ready(transition_id)
            except Exception:
                await state._recover_from_invalid_commit(transition_id)

    WS.received_message = received_message
    WS.received_binary_message = received_binary_message

    # ── VoiceClient: never send unencrypted frames into an E2EE call ────────
    orig_get_packet = vcm.VoiceClient._get_voice_packet

    def _get_voice_packet(self, data: bytes):
        conn = self._connection
        if conn.dave_session and conn.can_encrypt and not conn.dave_session.can_encrypt:
            # After a welcome there is no key until the transition is executed: drop the frame
            return None
        return orig_get_packet(self, data)  # encrypts with DAVE when can_encrypt, as before

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> None:
        self.checked_add("sequence", 1, 65535)
        encoded = self.encoder.encode(data, self.encoder.SAMPLES_PER_FRAME) if encode else data
        packet = self._get_voice_packet(encoded)
        if packet is not None:
            try:
                self._connection.send_packet(packet)
            except OSError:
                pass
        self.checked_add("timestamp", discord.opus.Encoder.SAMPLES_PER_FRAME, 4294967295)

    vcm.VoiceClient._get_voice_packet = _get_voice_packet
    vcm.VoiceClient.send_audio_packet = send_audio_packet

    APPLIED = True
    print("OK: dave_fix: DAVE-исправление discord.py #10548 применено (discord.py 2.7.1, davey 0.2)")
    return True
