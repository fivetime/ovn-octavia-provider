#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.
#

import os
from unittest import mock
import uuid as uuidlib

from neutron.tests import base  # noqa: N530
from ovs.db import data as ovs_data
from ovs.db import idl as ovs_idl
from ovsdbapp.backend import ovs_idl as real_ovs_idl
from ovsdbapp.backend.ovs_idl import idlutils

from oslo_serialization import jsonutils

from ovn_octavia_provider.common import config as ovn_config
from ovn_octavia_provider.common import constants as ovn_const
from ovn_octavia_provider.ovsdb import impl_idl_ovn

basedir = os.path.dirname(os.path.abspath(__file__))
schema_files = {
    'OVN_Northbound': os.path.join(basedir,
                                   '..', 'schemas', 'ovn-nb.ovsschema'),
    'OVN_Southbound': os.path.join(basedir,
                                   '..', 'schemas', 'ovn-sb.ovsschema')}


class TestOvnNbIdlForLb(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        ovn_config.register_opts()
        self.mock_gsh = mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=schema_files['OVN_Northbound'])).start()
        self.idl = impl_idl_ovn.OvnNbIdlForLb()

    def test__get_ovsdb_helper(self):
        self.mock_gsh.reset_mock()
        self.idl._get_ovsdb_helper('foo')
        self.mock_gsh.assert_called_once_with('foo', 'OVN_Northbound')

    def test_setlock(self):
        with mock.patch.object(impl_idl_ovn.OvnNbIdlForLb,
                               'set_lock') as set_lock:
            self.idl = impl_idl_ovn.OvnNbIdlForLb(event_lock_name='foo')
        set_lock.assert_called_once_with('foo')


class TestLsHasHealthCheckSource(base.BaseTestCase):
    """The question is asked of a real IDL fed with server updates."""

    SOURCE = '10.0.0.53'

    def setUp(self):
        super().setUp()
        ovn_config.register_opts()
        mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=schema_files['OVN_Northbound'])).start()
        self.idl = impl_idl_ovn.OvnNbIdlForLb(notifier=False)
        self.lbs = self.idl.tables['Load_Balancer'].rows
        self.index = self.lbs.indexes[impl_idl_ovn.IpPortMappingIndex.NAME]
        self.api = mock.Mock(tables=self.idl.tables)
        self.api.lookup.side_effect = self._lookup
        self.ports = {}
        for switch in ('a', 'b'):
            self.ports[switch] = self._insert(
                'Logical_Switch_Port', name=f'member-{switch}')
            self._insert('Logical_Switch', name=switch, ports=[
                'uuid', str(self.ports[switch])])

    def _lookup(self, table, name):
        for row in self.idl.tables[table].rows.values():
            if row.name == name:
                return row
        raise idlutils.RowNotFound(table=table, col='name', match=name)

    def _update(self, table, uuid, change):
        self.idl._Idl__parse_update(
            {table: {str(uuid): change}}, ovs_idl.OVSDB_UPDATE2)

    def _insert(self, table, **columns):
        uuid = uuidlib.uuid4()
        self._update(table, uuid, {'insert': columns})
        return uuid

    def _insert_lb(self, mappings, monitored=True):
        columns = {'name': 'lb', 'ip_port_mappings': [
            'map', [list(item) for item in mappings.items()]]}
        if monitored:
            columns['health_check'] = ['uuid', str(self._insert(
                'Load_Balancer_Health_Check', vip='10.0.0.9:80'))]
        return self._insert('Load_Balancer', **columns)

    def _used(self, switch, source=SOURCE):
        cmd = impl_idl_ovn.LsHasHealthCheckSourceCommand(
            self.api, switch, source)
        cmd.run_idl(None)
        return cmd.result

    def test_same_address_on_another_network(self):
        self._insert_lb({'10.0.0.10': f'member-a:{self.SOURCE}'})
        self.assertTrue(self._used('a'))
        self.assertFalse(self._used('b'))

    def test_address_is_matched_whole(self):
        self._insert_lb({'10.0.0.10': f'member-a:{self.SOURCE}'})
        self.assertFalse(self._used('a', '10.0.0.5'))

    def test_ipv6(self):
        self._insert_lb({'[fd00::10]': 'member-a:[fd00::53]'})
        self.assertTrue(self._used('a', 'fd00::53'))
        self.assertFalse(self._used('a', 'fd00::5'))

    def test_not_monitored(self):
        self._insert_lb({'10.0.0.10': f'member-a:{self.SOURCE}'},
                        monitored=False)
        self.assertFalse(self._used('a'))

    def test_last_of_two_load_balancers(self):
        mappings = {'10.0.0.10': f'member-a:{self.SOURCE}'}
        first = self._insert_lb(mappings)
        second = self._insert_lb(mappings)
        self._update('Load_Balancer', first, {'delete': None})
        self.assertTrue(self._used('a'))
        self._update('Load_Balancer', second, {'delete': None})
        self.assertFalse(self._used('a'))
        self.assertEqual({}, self.index._uuids)

    def test_follows_updates(self):
        mapping = ['10.0.0.10', f'member-a:{self.SOURCE}']
        lb = self._insert_lb({})
        # A modify carries the difference: the same key and value again
        # takes the entry out.
        self._update('Load_Balancer', lb, {'modify': {
            'ip_port_mappings': ['map', [mapping]]}})
        self.assertTrue(self._used('a'))
        self._update('Load_Balancer', lb, {'modify': {'name': 'renamed'}})
        self.assertTrue(self._used('a'))
        self._update('Load_Balancer', lb, {'modify': {
            'ip_port_mappings': ['map', [mapping]]}})
        self.assertFalse(self._used('a'))
        self.assertEqual({}, self.index._uuids)

    def test_indexes_what_the_server_sent(self):
        lb = self._insert_lb({'10.0.0.10': f'member-a:{self.SOURCE}'})
        row = self.lbs[lb]
        # Our own transaction, in flight and about to fail, drops the entry
        # while another client's change of the column arrives.
        row.__dict__['_changes'] = {
            'ip_port_mappings': ovs_data.Datum.default(
                row._table.columns['ip_port_mappings'].type)}
        self._update('Load_Balancer', lb, {'modify': {'ip_port_mappings': [
            'map', [['10.0.0.11', 'other:10.0.0.60']]]}})
        row.__dict__['_changes'] = {}
        self.assertTrue(self._used('a'))
        self.assertEqual((lb,), self.index.get('other:10.0.0.60'))

    def test_notification_failure(self):
        # Two rows in one update, and whoever listens fails on the first.
        mappings = {'10.0.0.10': f'member-a:{self.SOURCE}'}
        changes = {}
        for name in ('first', 'second'):
            lb = self._insert_lb({}, monitored=True)
            changes[str(lb)] = {'modify': {'ip_port_mappings': [
                'map', [list(item) for item in mappings.items()]]}}
        with mock.patch.object(self.idl, 'notify', side_effect=ValueError):
            self.assertRaises(ValueError, self.idl._Idl__parse_update,
                              {'Load_Balancer': changes},
                              ovs_idl.OVSDB_UPDATE2)
        self.assertEqual(
            2, len(self.index.get(f'member-a:{self.SOURCE}')))

    def test_reconnection(self):
        self._insert_lb({'10.0.0.10': f'member-a:{self.SOURCE}'})
        self.idl._Idl__clear()
        self.assertEqual({}, self.index._uuids)

    def test_transaction_that_fails(self):
        lb = self._insert_lb({'10.0.0.10': f'member-a:{self.SOURCE}'})
        txn = ovs_idl.Transaction(self.idl)
        self.lbs[lb].ip_port_mappings = {}
        txn.insert(self.idl.tables['Load_Balancer'])
        self.assertTrue(self._used('a'))
        self.lbs[lb].delete()
        txn.abort()
        self.assertTrue(self._used('a'))

    def test_not_taken_for_an_index_of_the_column(self):
        mappings = {'10.0.0.10': f'member-a:{self.SOURCE}'}
        self._insert_lb(mappings)
        self.assertFalse(idlutils.index_condition_match(
            self.idl.tables['Load_Balancer'],
            ('ip_port_mappings', '=', mappings)))

    def test_switch_not_found(self):
        self.assertRaises(idlutils.RowNotFound, self._used, 'gone')


class TestOvnSbIdlForLb(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        ovn_config.register_opts()
        self.mock_gsh = mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=schema_files['OVN_Southbound'])).start()
        self.idl = impl_idl_ovn.OvnSbIdlForLb()

    @mock.patch.object(real_ovs_idl.Backend, 'autocreate_indices', mock.Mock(),
                       create=True)
    def test_start_reuses_connection(self):
        with mock.patch('ovsdbapp.backend.ovs_idl.connection.Connection',
                        side_effect=lambda x, timeout: mock.Mock()):
            idl1 = impl_idl_ovn.OvnSbIdlForLb()
            ret1 = idl1.start()
            id1 = id(ret1.ovsdb_connection)
            idl2 = impl_idl_ovn.OvnSbIdlForLb()
            ret2 = idl2.start()
            id2 = id(ret2.ovsdb_connection)
            self.assertEqual(id1, id2)

    @mock.patch('ovsdbapp.backend.ovs_idl.connection.Connection')
    def test_stop(self, mock_conn):
        mock_conn.stop.return_value = False
        with (
            mock.patch.object(
                self.idl.notify_handler, 'shutdown')) as mock_notify, (
                mock.patch.object(self.idl, 'close')) as mock_close:
            self.idl.start()
            self.idl.stop()
        mock_notify.assert_called_once_with()
        mock_close.assert_called_once_with()

    @mock.patch('ovsdbapp.backend.ovs_idl.connection.Connection')
    def test_stop_no_connection(self, mock_conn):
        mock_conn.stop.return_value = False
        with (
            mock.patch.object(
                self.idl.notify_handler, 'shutdown')) as mock_notify, (
                mock.patch.object(self.idl, 'close')) as mock_close:
            self.idl.stop()
        mock_notify.assert_called_once_with()
        mock_close.assert_called_once_with()

    def test_setlock(self):
        with mock.patch.object(impl_idl_ovn.OvnSbIdlForLb,
                               'set_lock') as set_lock:
            self.idl = impl_idl_ovn.OvnSbIdlForLb(event_lock_name='foo')
        set_lock.assert_called_once_with('foo')


class TestLbUpdateMemberStatusCommand(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.lb = mock.Mock(external_ids={
            'other': 'kept',
            ovn_const.OVN_MEMBER_STATUS_KEY: jsonutils.dumps(
                {'a': 'ONLINE', 'b': 'ERROR'})})
        self.api = mock.Mock()
        self.api.lookup.return_value = self.lb

    def _run(self, statuses):
        impl_idl_ovn.LbUpdateMemberStatusCommand(
            self.api, 'lb', statuses).run_idl(mock.Mock())
        return self.lb.external_ids

    def test_merges_into_the_row_as_read_at_commit(self):
        # The row is read, and verified, when the transaction is built,
        # so a status stored meanwhile survives the retry.
        external_ids = self._run({'b': 'ONLINE', 'c': 'NO_MONITOR'})
        self.api.lookup.assert_called_once_with('Load_Balancer', 'lb')
        self.lb.verify.assert_called_once_with('external_ids')
        self.assertEqual(
            {'a': 'ONLINE', 'b': 'ONLINE', 'c': 'NO_MONITOR'},
            jsonutils.loads(external_ids[ovn_const.OVN_MEMBER_STATUS_KEY]))
        self.assertEqual('kept', external_ids['other'])

    def test_drops_entries_and_the_key_once_empty(self):
        external_ids = self._run({'a': None, 'b': None, 'd': None})
        self.assertNotIn(ovn_const.OVN_MEMBER_STATUS_KEY, external_ids)
        self.assertEqual('kept', external_ids['other'])

    def test_starts_from_nothing_stored(self):
        self.lb.external_ids = {}
        external_ids = self._run({'a': 'ONLINE'})
        self.assertEqual(
            {'a': 'ONLINE'},
            jsonutils.loads(external_ids[ovn_const.OVN_MEMBER_STATUS_KEY]))
