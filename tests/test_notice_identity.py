"""Fail-closed sender identity: a wrong, unbound or unverifiable account posts nothing."""
import unittest
from unittest.mock import Mock

from router.cli import TransportIdentityError, bind_transport_identity
from router.mm import AiCrew, IdentityMismatch
from router.store import Store

BOT = {'id': '380ad79c9e65f1c2451dfd4cb6', 'username': 'ag_user001'}
PERSONAL = {'id': '55de4c4070d52884fa85c0e7d1', 'username': 'user001'}


class Meta:
    """Minimal store stand-in: the gate only persists a verdict."""

    def __init__(self):
        self.meta = {}

    def set_meta(self, key, value):
        self.meta[key] = value


def sender(me, error=None, identity=None):
    client = AiCrew('unused', identity=identity)
    if error is not None:
        def get(path):
            raise error
    else:
        def get(path):
            return dict(me)
    client.get = get
    client.call = Mock(return_value={'ok': True})
    return client


class IdentityGateTests(unittest.TestCase):
    def test_personal_ticket_is_refused_and_sends_nothing(self):
        store = Meta()
        client = sender(PERSONAL, identity={'user_id': BOT['id'],
                                            'username': BOT['username']})
        with self.assertRaises(TransportIdentityError):
            bind_transport_identity(client, {'expected_user_id': BOT['id'],
                                             'expected_username': BOT['username']}, store)
        client.call.assert_not_called()
        self.assertEqual('mismatch', store.meta['outbox_identity']['state'])
        self.assertEqual(BOT['id'], store.meta['outbox_identity']['expected_user_id'])

    def test_correct_bot_is_verified(self):
        client = sender(BOT, identity={'user_id': BOT['id'], 'username': BOT['username']})
        record = bind_transport_identity(client, {'expected_user_id': BOT['id'],
                                                  'expected_username': BOT['username']})
        self.assertEqual('verified', record['state'])
        self.assertEqual('ag_user001', record['username'])
        client.call.assert_not_called()

    def test_username_drift_is_refused(self):
        client = sender({'id': BOT['id'], 'username': 'someone-else'},
                        identity={'user_id': BOT['id'], 'username': BOT['username']})
        with self.assertRaises(TransportIdentityError):
            bind_transport_identity(client, {'expected_user_id': BOT['id'],
                                             'expected_username': BOT['username']})

    def test_unbound_configuration_fails_closed(self):
        store = Meta()
        client = sender(BOT)
        with self.assertRaises(TransportIdentityError):
            bind_transport_identity(client, {}, store)
        self.assertEqual('unbound', store.meta['outbox_identity']['state'])
        client.call.assert_not_called()

    def test_identity_lookup_failure_fails_closed(self):
        store = Meta()
        client = sender(BOT, error=RuntimeError('MM transport down'))
        with self.assertRaises(TransportIdentityError):
            bind_transport_identity(client, {'expected_user_id': BOT['id']}, store)
        self.assertEqual('lookup_failed', store.meta['outbox_identity']['state'])
        client.call.assert_not_called()

    def test_send_path_rechecks_a_swapped_ticket(self):
        client = sender(PERSONAL, identity={'user_id': BOT['id'],
                                            'username': BOT['username']})
        with self.assertRaises(IdentityMismatch):
            client.send({'channel_id': 'c'}, 'ok', 'k')
        client.call.assert_not_called()

    def test_blocked_gate_leaves_the_notice_pending(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        store.enqueue_notice({'channel_id': 'c'}, '正文', 'k1')
        client = sender(PERSONAL, identity={'user_id': BOT['id']})
        with self.assertRaises(TransportIdentityError):
            bind_transport_identity(client, {'expected_user_id': BOT['id']}, store)
        self.assertEqual(1, len(store.outbox_pending()))
        client.call.assert_not_called()
