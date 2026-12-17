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


class _FedIdl(base.BaseTestCase):
    """A real IDL fed with server updates."""

    def setUp(self):
        super().setUp()
        ovn_config.register_opts()
        mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=schema_files['OVN_Northbound'])).start()
        self.idl = impl_idl_ovn.OvnNbIdlForLb(notifier=False)
        self.lbs = self.idl.tables['Load_Balancer'].rows

    def _update(self, table, uuid, change):
        self.idl._Idl__parse_update(
            {table: {str(uuid): change}}, ovs_idl.OVSDB_UPDATE2)

    def _insert(self, table, **columns):
        uuid = uuidlib.uuid4()
        self._update(table, uuid, {'insert': columns})
        return uuid


class TestLsHasHealthCheckSource(_FedIdl):

    SOURCE = '10.0.0.53'

    def setUp(self):
        super().setUp()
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


class TestFindByIndex(_FedIdl):

    def setUp(self):
        super().setUp()
        self.api = mock.Mock(tables=self.idl.tables)

    def _find(self, method, *args):
        cmd = getattr(impl_idl_ovn.OvsdbNbOvnIdl, method)(self.api, *args)
        cmd.run_idl(None)
        return {row.uuid for row in cmd.result}

    @staticmethod
    def _map(**values):
        return ['map', [[k, v] for k, v in values.items()]]

    def test_load_balancer_of_a_pool(self):
        lb = self._insert('Load_Balancer', name='a', external_ids=self._map(
            **{'pool_1': 'member_x', 'pool_2:D': '', 'listener_3': '80:pool_3',
               'enabled': 'True'}))
        self._insert('Load_Balancer', name='b',
                     external_ids=self._map(pool_4=''))
        self.assertEqual({lb}, self._find('lb_find_by_pool_key', 'pool_1'))
        self.assertEqual({lb}, self._find('lb_find_by_pool_key', 'pool_2:D'))
        for absent in ('pool_2', 'pool_3', 'listener_3', 'pool_'):
            self.assertEqual(set(), self._find('lb_find_by_pool_key', absent))

    def test_pool_disabled(self):
        lb = self._insert('Load_Balancer', name='a',
                          external_ids=self._map(pool_1='m'))
        self._update('Load_Balancer', lb, {'modify': {
            'external_ids': self._map(**{'pool_1': 'm', 'pool_1:D': 'm'})}})
        self.assertEqual(set(), self._find('lb_find_by_pool_key', 'pool_1'))
        self.assertEqual({lb}, self._find('lb_find_by_pool_key', 'pool_1:D'))

    def test_load_balancer_of_a_health_monitor(self):
        key = ovn_const.LB_EXT_IDS_HMS_KEY
        lbs = [self._insert('Load_Balancer', name=name, external_ids=self._map(
            **{key: jsonutils.dumps(hms)}))
            for name, hms in (('a', ['hm-1', 'hm-2']), ('b', ['hm-2']))]
        find = 'lb_find_by_health_monitor'
        self.assertEqual({lbs[0]}, self._find(find, 'hm-1'))
        self.assertEqual(set(lbs), self._find(find, 'hm-2'))
        self.assertEqual(set(), self._find(find, 'hm'))

    def test_health_monitors_that_cannot_be_read(self):
        # Failing would leave the rows of the IDL half updated.
        for stored in ('', 'hm-1', '{"hm-1": 1}', '[["hm-1"], 1, null]', '1'):
            self._insert('Load_Balancer', name='a', external_ids=self._map(
                **{ovn_const.LB_EXT_IDS_HMS_KEY: stored}))
        self.assertEqual(5, len(self.lbs))
        self.assertEqual(
            set(), self._find('lb_find_by_health_monitor', 'hm-1'))

    def test_health_checks_of_a_health_monitor(self):
        key = ovn_const.LB_EXT_IDS_HM_KEY
        checks = [self._insert('Load_Balancer_Health_Check', vip=vip,
                               external_ids=self._map(**{key: hm}))
                  for vip, hm in (('10.0.0.1:80', 'hm-1'),
                                  ('198.51.100.1:80', 'hm-1'),
                                  ('10.0.0.2:80', 'hm-2'))]
        self._insert('Load_Balancer_Health_Check', vip='10.0.0.3:80')
        self.assertEqual(set(checks[:2]), self._find(
            'lbhc_find_by_health_monitor', 'hm-1'))

    def test_load_balancers_of_a_health_check_event(self):
        def insert(protocol, member='10.0.0.10'):
            return self._insert(
                'Load_Balancer', name='a', protocol=protocol,
                ip_port_mappings=self._map(**{member: 'lsp:10.0.0.53'}))
        tcp = insert('tcp')
        insert('udp')
        insert('tcp', '10.0.0.11')
        insert(['set', []])
        self.assertEqual({tcp}, self._find(
            'lb_find_by_ip_port_mapping', 'lsp:10.0.0.53',
            ('ip_port_mappings', '=', {'10.0.0.10': 'lsp:10.0.0.53'}),
            ('protocol', '=', 'tcp')))


class TestServiceMonitorFindByPort(base.BaseTestCase):

    def test_find(self):
        ovn_config.register_opts()
        mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=schema_files['OVN_Southbound'])).start()
        idl = impl_idl_ovn.OvnSbIdlForLb()
        uuids = []
        for port, number in (('lsp-1', 80), ('lsp-1', 81), ('lsp-2', 80)):
            uuids.append(uuidlib.uuid4())
            idl._Idl__parse_update({'Service_Monitor': {str(uuids[-1]): {
                'insert': {'logical_port': port, 'ip': '10.0.0.1',
                           'port': number}}}}, ovs_idl.OVSDB_UPDATE2)
        cmd = impl_idl_ovn.OvsdbSbOvnIdl.service_monitor_find_by_port(
            mock.Mock(tables=idl.tables), 'lsp-1', ('port', '=', 80))
        cmd.run_idl(None)
        self.assertEqual([uuids[0]], [row.uuid for row in cmd.result])


class TestServiceMonitorFindByChassis(base.BaseTestCase):

    def test_find(self):
        ovn_config.register_opts()
        # Newer than the schema here, which has no chassis_name yet.
        schema = jsonutils.loads(open(schema_files['OVN_Southbound']).read())
        schema['tables']['Service_Monitor']['columns']['chassis_name'] = {
            'type': 'string'}
        location = self.get_temp_file_path('ovn-sb.ovsschema')
        with open(location, 'w') as f:
            f.write(jsonutils.dumps(schema))
        mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=location)).start()
        idl = impl_idl_ovn.OvnSbIdlForLb()

        def update(uuid, change):
            idl._Idl__parse_update({'Service_Monitor': {str(uuid): change}},
                                   ovs_idl.OVSDB_UPDATE2)

        def find(chassis, *conditions):
            cmd = impl_idl_ovn.OvsdbSbOvnIdl.service_monitor_find_by_chassis(
                mock.Mock(tables=idl.tables), chassis, *conditions)
            cmd.run_idl(None)
            return {row.uuid for row in cmd.result}

        uuids = []
        for chassis, port in (('ch-1', 80), ('ch-1', 81), ('ch-2', 80)):
            uuids.append(uuidlib.uuid4())
            update(uuids[-1], {'insert': {'chassis_name': chassis,
                                          'ip': '10.0.0.1', 'port': port}})
        self.assertEqual(set(uuids[:2]), find('ch-1'))
        self.assertEqual({uuids[0]}, find('ch-1', ('port', '=', 80)))
        update(uuids[0], {'modify': {'chassis_name': 'ch-2'}})
        self.assertEqual({uuids[1]}, find('ch-1'))
        self.assertEqual({uuids[0], uuids[2]}, find('ch-2'))
        update(uuids[1], {'delete': None})
        self.assertEqual(set(), find('ch-1'))
        index = idl.tables['Service_Monitor'].rows.indexes[
            impl_idl_ovn.ServiceMonitorChassisIndex.NAME]
        self.assertNotIn('ch-1', index._uuids)
        idl._Idl__clear()
        self.assertEqual(set(), find('ch-2'))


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
