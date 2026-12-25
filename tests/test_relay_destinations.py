"""Where a relay question goes: resolution order, room qualification, refusals."""
import json

import pytest

from istota import db, user_profiles
from istota.relay import relays
from istota.relay import destinations as dest
from istota.relay import requests
from istota.config import UserConfig
from . import test_relay_questions

setup = test_relay_questions.setup
hold = test_relay_questions.hold


def _bob_room(config, name='assistant'):
    with db.get_db(config.db_path) as conn:
        handle = db.create_web_chat_room(conn, 'bob', name)
    return handle.token


def _prefer(config, value):
    user_profiles.ensure_profile(config.db_path, 'bob', display_name='Bob')
    user_profiles.update_profile(config.db_path, 'bob', relay_delivery=value)


def _sms(config, number='+15557654321'):
    config.sms.enabled = True
    config.users['bob'].sms_phone_number = number


def resolve(config, requested=None):
    with db.get_db(config.db_path) as conn:
        return dest.resolve_destination(conn, config, recipient_user_id='bob', requested=requested)


class TestTheResolutionOrder:
    def test_no_preference_and_no_via_is_the_default_room(self, setup):
        config = setup[0]
        token = _bob_room(config)
        found = resolve(config)
        assert found['kind'] == 'room' and found['room_token'] == token
        assert found['label'] == "Bob's room #assistant"

    def test_via_is_honoured_when_the_recipient_has_no_preference(self, setup):
        config = setup[0]
        _bob_room(config)
        _sms(config)
        assert resolve(config, 'whatsapp')['kind'] == 'whatsapp'
        assert resolve(config, 'sms')['kind'] == 'sms'

    def test_the_preference_beats_the_askers_via(self, setup):
        config = setup[0]
        _bob_room(config)
        _sms(config)
        _prefer(config, 'whatsapp')
        assert resolve(config, 'sms')['kind'] == 'whatsapp'
        assert resolve(config, 'room')['kind'] == 'whatsapp'

    def test_an_unusable_preference_falls_to_the_room_never_to_via(self, setup):
        config = setup[0]
        token = _bob_room(config)
        _sms(config)
        _prefer(config, 'sms')
        config.users['bob'].sms_phone_number = ''
        # WhatsApp is usable and named by the asker; the recipient chose SMS,
        # which fails, so the answer is their room and not the asker's choice.
        found = resolve(config, 'whatsapp')
        assert found['kind'] == 'room' and found['room_token'] == token

    def test_an_unusable_preference_with_no_room_is_the_room_refusal(self, setup):
        config = setup[0]
        _prefer(config, 'sms')
        with pytest.raises(requests.RequestError, match='recipient_has_no_private_room'):
            resolve(config, 'whatsapp')

    def test_an_unknown_stored_preference_is_no_preference(self, setup):
        config = setup[0]
        _bob_room(config)
        _prefer(config, 'carrier-pigeon')
        assert resolve(config, 'whatsapp')['kind'] == 'whatsapp'


class TestTheRefusals:
    def test_each_named_transport_says_what_failed(self, setup):
        config = setup[0]
        config.users['carol'] = UserConfig(display_name='Carol')
        with db.get_db(config.db_path) as conn:
            with pytest.raises(requests.RequestError, match='recipient_not_on_whatsapp'):
                dest.resolve_destination(conn, config, recipient_user_id='carol', requested='whatsapp')
            with pytest.raises(requests.RequestError, match='sms_unavailable'):
                dest.resolve_destination(conn, config, recipient_user_id='carol', requested='sms')
            config.sms.enabled = True
            with pytest.raises(requests.RequestError, match='recipient_not_on_sms'):
                dest.resolve_destination(conn, config, recipient_user_id='carol', requested='sms')
            config.whatsapp.enabled = False
            with pytest.raises(requests.RequestError, match='whatsapp_unavailable'):
                dest.resolve_destination(conn, config, recipient_user_id='bob', requested='whatsapp')
            with pytest.raises(requests.RequestError, match='recipient_has_no_private_room'):
                dest.resolve_destination(conn, config, recipient_user_id='carol', requested=None)
            with pytest.raises(requests.RequestError, match='invalid_via'):
                dest.resolve_destination(conn, config, recipient_user_id='bob', requested='talk')


class TestRoomQualification:
    def test_a_pinned_default_room_somebody_else_is_in_does_not_qualify(self, setup):
        config = setup[0]
        token = _bob_room(config)
        user_profiles.ensure_profile(config.db_path, 'bob', display_name='Bob')
        user_profiles.update_profile(config.db_path, 'bob', default_room=token)
        with db.get_db(config.db_path) as conn:
            db.add_room_member(conn, token, 'alice')
            # A pin stops answering once the room is shared (multiplayer
            # Stage 15), so the relay has no private room to fall back to.
            handle = db.default_web_room(conn, 'bob')
            assert handle is None or handle.token != token
        with pytest.raises(requests.RequestError, match='recipient_has_no_private_room'):
            resolve(config, 'room')

    def test_an_archived_room_does_not_qualify_and_none_is_created(self, setup):
        config = setup[0]
        token = _bob_room(config)
        with db.get_db(config.db_path) as conn:
            db.set_room_archived(conn, token, True)
            conn.execute('UPDATE web_chat_rooms SET archived=1 WHERE token=?', (token,))
        with pytest.raises(requests.RequestError, match='recipient_has_no_private_room'):
            resolve(config)
        with db.get_db(config.db_path) as conn:
            assert [r.token for r in db.list_rooms(conn, 'bob', include_archived=True)] == [token]

    def test_a_talk_binding_is_captured_and_moves_the_fingerprint(self, setup):
        config = setup[0]
        token = _bob_room(config)
        plain = resolve(config)
        assert plain['talk_ref'] is None
        assert resolve(config)['fingerprint'] == plain['fingerprint']
        with db.get_db(config.db_path) as conn:
            db.add_room_binding(conn, token, 'talk', 'bob-talk')
        bound = resolve(config)
        assert bound['talk_ref'] == 'bob-talk'
        assert bound['fingerprint'] != plain['fingerprint']
        assert bound['fingerprint'] == dest.destination_fingerprint(bound)


class TestWhatIsStoredAndRendered:
    def test_the_stored_destination_carries_no_number_or_binding(self, setup):
        config = setup[0]
        _bob_room(config)
        _sms(config)
        for requested in ('room', 'whatsapp', 'sms'):
            stored = dest.stored_destination(resolve(config, requested))
            assert 'fingerprint' not in stored and '+1555' not in json.dumps(stored)
        assert resolve(config, 'sms')['fingerprint'] == requests.text_hash('+15557654321')

    @pytest.mark.parametrize('kind,instruction', [
        ('room', 'To answer Alice Example, reply to this message.'),
        ('whatsapp', 'To send your answer to Alice Example, reply to this message or send !relay reply R <answer>.'),
        ('sms', 'To answer Alice Example, send !relay reply R <answer>.'),
    ])
    def test_only_the_reply_instruction_varies(self, setup, kind, instruction):
        config = setup[0]
        wording = dest.render_question(config, asker='alice', text='What time?',
                                       destination={'kind': kind}, relay_id='R')
        assert wording.endswith(instruction + ' Only that answer will be shared.')
        assert 'Alice Example (alice):\n\nWhat time?\n\n' in wording

    def test_nothing_is_shortened_to_fit(self, setup):
        config = setup[0]
        config.sms.max_segments = 1
        wording = 'x' * 200
        with pytest.raises(requests.RequestError, match='invalid_rendering'):
            dest.fit_question(config, {'kind': 'sms'}, wording)
        assert dest.fit_question(config, {'kind': 'sms'}, 'short')[0] == 'short'
        long = 'y' * 30001
        with pytest.raises(requests.RequestError, match='invalid_rendering'):
            dest.fit_question(config, {'kind': 'room', 'talk_ref': 'talk'}, long)
        assert dest.fit_question(config, {'kind': 'room', 'talk_ref': None}, long) == (long, None)


class TestTheHoldGate:
    """Until SMS can be delivered, holding one is refused."""

    @pytest.mark.parametrize('via', [None, 'room'])
    def test_a_room_question_is_held_and_names_its_room(self, setup, via):
        config = setup[0]
        token = _bob_room(config)
        held = hold(setup, via=via)
        assert held['status'] == 'held'
        assert "through Bob's room #assistant?" in held['preview']
        with db.get_db(config.db_path) as conn:
            row = conn.execute('SELECT surface,destination,provider,binding_fingerprint FROM message_relays WHERE id=?',
                               (held['relay_id'],)).fetchone()
        assert row['surface'] == 'room' and row['provider'] == 'room'
        assert json.loads(row['destination'])['room_token'] == token
        assert row['binding_fingerprint'] == dest.destination_fingerprint(
            {'kind': 'room', 'room_token': token, 'talk_ref': None})

    def test_an_sms_question_is_held_with_the_number_frozen_as_a_hash(self, setup):
        config = setup[0]
        _bob_room(config)
        _sms(config)
        config.sms.max_segments = 4
        held = hold(setup, via='sms')
        assert held['status'] == 'held'
        with db.get_db(config.db_path) as conn:
            row = conn.execute('SELECT surface,destination,provider,binding_fingerprint FROM message_relays WHERE id=?',
                               (held['relay_id'],)).fetchone()
        assert row['surface'] == 'sms' and row['provider'] == config.sms.provider
        assert row['binding_fingerprint'] == requests.text_hash('+15557654321')
        assert json.loads(row['destination']) == {'kind': 'sms', 'label': "Bob's SMS"}

    def test_the_preference_can_route_a_plain_ask_to_whatsapp(self, setup):
        config = setup[0]
        _bob_room(config)
        _prefer(config, 'whatsapp')
        held = hold(setup, via=None)
        assert held['status'] == 'held'

    def test_the_whatsapp_hold_records_its_destination_and_names_it(self, setup):
        config = setup[0]
        held = hold(setup)
        assert "through Bob's WhatsApp?" in held['preview']
        assert '+1555' not in held['preview']
        with db.get_db(config.db_path) as conn:
            row = conn.execute('SELECT surface,destination,provider FROM message_relays WHERE id=?',
                               (held['relay_id'],)).fetchone()
        assert row['surface'] == 'whatsapp' and row['provider'] == config.whatsapp.provider
        assert json.loads(row['destination']) == {'kind': 'whatsapp', 'label': "Bob's WhatsApp"}

    def test_an_unknown_via_is_refused(self, setup):
        with pytest.raises(requests.RequestError, match='invalid_via'):
            hold(setup, via='talk')

    def test_a_block_outranks_every_destination_code(self, setup):
        config = setup[0]
        with db.get_db(config.db_path) as conn:
            relays.block(conn, actor_user_id='bob', asker_user_id='alice')
        for via in (None, 'room', 'sms', 'whatsapp'):
            with pytest.raises(requests.RequestError, match='recipient_unavailable'):
                hold(setup, via=via)


def options(config, user_id='bob'):
    with db.get_db(config.db_path) as conn:
        found = dest.relay_delivery_options(conn, config, user_id=user_id)
    return {entry['value']: entry['available'] for entry in found}


class TestTheSettingsOptions:
    """`relay_delivery_options` is the resolver asked kind by kind, not a copy of it."""

    def test_every_value_is_offered_in_order(self, setup):
        config = setup[0]
        with db.get_db(config.db_path) as conn:
            found = dest.relay_delivery_options(conn, config, user_id='bob')
        assert [entry['value'] for entry in found] == list(user_profiles.RELAY_DELIVERY_VALUES)

    def test_availability_follows_what_the_resolver_would_accept(self, setup):
        config = setup[0]
        # Bob has a WhatsApp binding from the fixture, no room and no SMS.
        assert options(config) == {'': True, 'room': False, 'whatsapp': True, 'sms': False}
        _bob_room(config)
        _sms(config)
        assert options(config) == {'': True, 'room': True, 'whatsapp': True, 'sms': True}

    def test_a_surface_switched_off_greys_out_even_with_a_binding(self, setup):
        config = setup[0]
        _sms(config)
        config.sms.enabled = False
        config.whatsapp.enabled = False
        found = options(config)
        assert found['whatsapp'] is False and found['sms'] is False

    def test_a_user_with_no_binding_cannot_pick_whatsapp(self, setup):
        config = setup[0]
        config.users['carol'] = UserConfig(display_name='Carol')
        assert options(config, 'carol')['whatsapp'] is False

    def test_an_available_option_is_one_the_resolver_then_honours(self, setup):
        config = setup[0]
        _bob_room(config)
        _sms(config)
        for kind, available in options(config).items():
            if not kind or not available:
                continue
            _prefer(config, kind)
            assert resolve(config)['kind'] == kind


class TestANumberOnHold:
    """Nothing is asked, answered or returned over it (#1384)."""

    @staticmethod
    def _hold(config, user_id):
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE whatsapp_user_bindings SET held_at = datetime('now'), hold_id = 'h' "
                "WHERE user_id = ?", (user_id,))

    @staticmethod
    def _bind_alice(config):
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_binding(conn, 'alice', bootstrap_phone_number='+15550009999')
            if config.whatsapp.provider == 'baileys':
                db.latch_whatsapp_jid(conn, 'alice', jid='15550009999@s.whatsapp.net')
            else:
                db.latch_whatsapp_bsuid(conn, 'alice', bsuid='US.ALICE', send_id='US.ALICE', username='')

    @pytest.mark.parametrize('surface', ['whatsapp', 'sms'])
    def test_it_is_no_destination(self, setup, surface):
        config = setup[0]
        _sms(config, '+15551234567')
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE whatsapp_user_bindings SET bootstrap_phone_number='+15551234567' WHERE user_id='bob'")
        kind = getattr(dest, f'_{surface}')
        with db.get_db(config.db_path) as conn:
            assert kind(conn, config, 'bob')['kind'] == surface
        self._hold(config, 'bob')
        with db.get_db(config.db_path) as conn, pytest.raises(requests.RequestError):
            kind(conn, config, 'bob')

    @pytest.mark.parametrize('surface', ['whatsapp', 'sms'])
    def test_a_frozen_request_is_refused_at_the_send(self, setup, surface):
        config = setup[0]
        _sms(config, '+15551234567')
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE whatsapp_user_bindings SET bootstrap_phone_number='+15551234567' WHERE user_id='bob'")
            found = getattr(dest, f'_{surface}')(conn, config, 'bob')
            row = {'recipient_user_id': 'bob', 'provider': found['provider'],
                   'binding_fingerprint': found['fingerprint']}
        check = requests._check_binding if surface == 'whatsapp' else requests._check_sms_number
        relay = {'surface': surface, **row}
        with db.get_db(config.db_path) as conn:
            assert check(conn, config, row)
            assert relays._destination_current(conn, config, relay, actor_user_id='bob', surface=surface)
        self._hold(config, 'bob')
        with db.get_db(config.db_path) as conn:
            assert not relays._destination_current(conn, config, relay, actor_user_id='bob', surface=surface)
            with pytest.raises(requests.RequestError):
                check(conn, config, row)

    @pytest.mark.parametrize('surface', ['whatsapp', 'sms'])
    def test_a_turn_from_it_is_no_origin(self, setup, surface):
        from istota.transport.sms import sms_conversation_token
        from istota.transport.whatsapp import whatsapp_conversation_token

        config = setup[0]
        self._bind_alice(config)
        config.sms.enabled = True
        config.users['alice'].sms_phone_number = '+15550009999'
        token = (sms_conversation_token if surface == 'sms' else whatsapp_conversation_token)('alice')

        def origin():
            with db.get_db(config.db_path) as conn:
                return relays.private_origin(
                    conn, config, actor_user_id='alice', surface=surface, conversation_token=token)

        assert origin()['surface'] == surface
        self._hold(config, 'alice')
        with pytest.raises(requests.RequestError):
            origin()

    def test_a_task_cannot_send_to_its_own_user_there(self, setup):
        config, task_id = setup[0], setup[1]
        self._bind_alice(config)

        def send(key):
            with db.get_db(config.db_path) as conn:
                return requests.enqueue_self_send(
                    conn, config, actor_user_id='alice', task_id=task_id, request_key=key, text='hello')

        assert send('one')
        self._hold(config, 'alice')
        with pytest.raises(requests.RequestError):
            send('two')
