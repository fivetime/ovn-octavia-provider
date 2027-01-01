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

import functools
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
        mock.patch.object(impl_idl_ovn.direct, 'transact',
                          side_effect=impl_idl_ovn.direct.DirectError).start()
        self.mock_gsh = mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=schema_files['OVN_Northbound'])).start()
        self.idl = impl_idl_ovn.OvnNbIdlForLb()

    def test__get_ovsdb_helper(self):
        self.mock_gsh.reset_mock()
        self.idl._get_ovsdb_helper('foo')
        self.mock_gsh.assert_called_once_with('foo', 'OVN_Northbound')

    def test_to_the_leader_of_the_cluster(self):
        self.assertEqual('tcp:127.0.0.1:6641', self.idl.conn_string)
        self.assertTrue(self.idl.leader_only)

    def test_through_relays_and_the_lock_still_on_the_cluster(self):
        ovn_config.cfg.CONF.set_override(
            'ovn_nb_relay_connection', ['tcp:r1:6641', 'tcp:r2:6641'],
            group='ovn')
        self.addCleanup(ovn_config.cfg.CONF.clear_override,
                        'ovn_nb_relay_connection', group='ovn')
        idl = impl_idl_ovn.OvnNbIdlForLb()
        self.assertEqual('tcp:r1:6641,tcp:r2:6641', idl.conn_string)
        self.assertFalse(idl.leader_only)
        self.assertIsNone(idl.lock_name)
        lock = impl_idl_ovn.OvnNbIdlForEventLock('foo')
        self.assertEqual('tcp:127.0.0.1:6641', lock.conn_string)
        self.assertTrue(lock.leader_only)
        self.assertEqual('foo', lock.lock_name)

    def test_setlock(self):
        with mock.patch.object(impl_idl_ovn.OvnNbIdlForEventLock,
                               'set_lock') as set_lock:
            lock = impl_idl_ovn.OvnNbIdlForEventLock('foo')
        set_lock.assert_called_once_with('foo')
        self.assertEqual({'NB_Global'}, set(lock.tables))
        # A connection waiting for a lock commits nothing.
        self.assertIsNone(self.idl.lock_name)

    def test_every_column_is_in_the_schema(self):
        for name, columns in impl_idl_ovn.OvnNbIdlForLb.TABLES.items():
            # The schema here is older than the options of load balancers.
            absent = {'options'} if name == 'Load_Balancer' else set()
            self.assertEqual(set(columns) - absent,
                             set(self.idl.tables[name].columns))

    def _marked(self, reply):
        with mock.patch.object(impl_idl_ovn.direct, 'transact',
                               side_effect=reply):
            idl = impl_idl_ovn.OvnNbIdlForLb()
        ports = idl.tables['Logical_Switch_Port'].condition_state.latest
        self.assertIn(ports, ([True], impl_idl_ovn.OvnNbIdlForLb.VIP_PORTS))
        return ports != [True]

    def test_only_the_vip_ports_once_all_are_marked(self):
        def ids(*items):
            return [[{'rows': [{'external_ids': [
                'map', [list(item) for item in items]]}]}]]
        key = 'ovn-octavia-provider:maintenance:vip-port-owner'
        self.assertTrue(self._marked(ids((key, 'done'))))
        self.assertFalse(self._marked(ids((key, 'started'))))
        self.assertFalse(self._marked(ids(('other', 'done'))))
        self.assertFalse(self._marked([[{'rows': []}]]))
        self.assertFalse(self._marked(impl_idl_ovn.direct.DirectError))


class _FedIdl(base.BaseTestCase):
    """A real IDL fed with server updates."""

    NOTIFIER = False

    def setUp(self):
        super().setUp()
        ovn_config.register_opts()
        mock.patch.object(impl_idl_ovn.ovsdb_monitor, 'NO_GC').start()
        mock.patch.object(impl_idl_ovn.direct, 'transact',
                          side_effect=impl_idl_ovn.direct.DirectError).start()
        mock.patch.object(
            idlutils, 'get_schema_helper',
            side_effect=lambda x, y: ovs_idl.SchemaHelper(
                location=schema_files['OVN_Northbound'])).start()
        self.idl = impl_idl_ovn.OvnNbIdlForLb(notifier=self.NOTIFIER)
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
        self.api.ls_ports.side_effect = self._ls_ports

    def _ls_ports(self, switch, columns):
        self.assertEqual(['name'], columns)
        if switch not in ('a', 'b'):
            raise idlutils.RowNotFound(table='Logical_Switch', col='name',
                                       match=switch)
        return [{'name': f'other-{switch}'}, {'name': f'member-{switch}'}]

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

    def test_router_interfaces_of_a_network(self):
        ports = []
        for name, network, gateway in (('lrp-1', 'neutron-net-1', 'False'),
                                       ('lrp-2', 'neutron-net-1', 'False'),
                                       ('lrp-3', 'neutron-net-2', 'False'),
                                       ('lrp-4', 'neutron-net-1', 'True')):
            ports.append(self._insert(
                'Logical_Router_Port', name=name, external_ids=self._map(
                    **{'neutron:network_name': network,
                       'neutron:is_ext_gw': gateway})))
        self._insert('Logical_Router_Port', name='of-no-one')
        find = 'lrp_find_by_network'
        self.assertEqual(set(ports[:2]), self._find(find, 'neutron-net-1'))
        self._update('Logical_Router_Port', ports[0], {'delete': None})
        self.assertEqual({ports[1]}, self._find(find, 'neutron-net-1'))


class TestRowIndex(base.BaseTestCase):

    def setUp(self):
        super().setUp()

        class Index(impl_idl_ovn.RowIndex):
            COLUMN = 'c'
            values = staticmethod(lambda value: value)
        self.index = Index()
        held = mock.Mock(**{'to_python.return_value': ['x']})
        self.rows = [mock.Mock(uuid=uuidlib.uuid4(), _data={'c': held},
                               _table=mock.Mock(columns=['c']))
                     for _ in range(3)]

    def _found(self):
        found = self.index.get('x')
        self.assertIsInstance(found, tuple)
        self.assertEqual(len(set(found)), len(found))
        return set(found)

    def test_rows_that_share_a_value(self):
        self.assertEqual(set(), self._found())
        expected = set()
        for row in self.rows:
            for _ in range(2):
                self.index.add(row)
            expected.add(row.uuid)
            self.assertEqual(expected, self._found())
        for row in self.rows:
            for _ in range(2):
                self.index.remove(row)
            expected.discard(row.uuid)
            self.assertEqual(expected, self._found())
        self.assertEqual({}, self.index._uuids)

    def test_another_row_leaves(self):
        self.index.add(self.rows[0])
        self.index.remove(self.rows[1])
        self.assertEqual({self.rows[0].uuid}, self._found())

    def test_rows_that_have_nothing_to_be_found_by(self):
        self.rows[0]._data = None
        self.rows[1]._table.columns = []
        for row in self.rows[:2]:
            self.index.add(row)
            self.index.remove(row)
        self.assertEqual({}, self.index._uuids)

    def test_with_a_python_ovs_that_reads_what_is_committed(self):
        class Row:
            uuid = uuidlib.uuid4()
            _data = {}
            _table = mock.Mock(columns=['c'])
            committed = mock.Mock(return_value=['x'])
        self.index.add(Row())
        Row.committed.assert_called_once_with('c')
        self.assertEqual({Row.uuid}, self._found())


class TestServerReads(base.BaseTestCase):
    """What others own is read from the server, by UUID."""

    def setUp(self):
        super().setUp()
        ovn_config.register_opts()
        # That of the copy: the configuration may be another one by then.
        self.api = mock.Mock(ovsdb_connection=mock.Mock(
            timeout=5, idl=mock.Mock(conn_string='tcp:192.0.2.1:6641')))
        self.api.lookup.return_value.uuid = self.parent = uuidlib.uuid4()
        self.api._read_referenced = functools.partial(
            impl_idl_ovn.OvsdbNbOvnIdl._read_referenced, self.api)
        self.sent = []
        self.answers = []
        mock.patch.object(impl_idl_ovn.direct, '_exchange',
                          side_effect=self._exchange).start()

    def _exchange(self, remote, request, watch, timeout):
        self.assertEqual('tcp:192.0.2.1:6641', remote)
        self.sent.append(request.params[1:])
        return mock.Mock(error=None, result=self.answers.pop(0))

    def test_ports_of_a_switch(self):
        ports = [uuidlib.uuid4(), uuidlib.uuid4()]
        self.answers = [
            [{'rows': [{'ports': ['set', [['uuid', str(port)]
                                          for port in ports]]}]}],
            # One went meanwhile.
            [{'rows': [{'name': 'p', 'addresses': ['set', ['m a', 'm b']]}]},
             {'rows': []}]]
        self.assertEqual(
            [{'name': 'p', 'addresses': {'m a', 'm b'}}],
            impl_idl_ovn.OvsdbNbOvnIdl.ls_ports(
                self.api, 'neutron-a', ['name', 'addresses']))
        self.api.lookup.assert_called_once_with('Logical_Switch', 'neutron-a')
        (first,), then = self.sent
        self.assertEqual([['_uuid', '==', ['uuid', str(self.parent)]]],
                         first['where'])
        self.assertEqual({str(port) for port in ports},
                         {op['where'][0][2][1] for op in then})
        self.assertEqual({('Logical_Switch_Port',
                           ('_uuid', 'name', 'addresses'))},
                         {(op['table'], tuple(op['columns'])) for op in then})

    def test_a_single_rule_of_a_router(self):
        nat = uuidlib.uuid4()
        self.answers = [[{'rows': [{'nat': ['uuid', str(nat)]}]}],
                        [{'rows': [{'_uuid': ['uuid', str(nat)]}]}]]
        self.assertEqual([{'_uuid': nat}], impl_idl_ovn.OvsdbNbOvnIdl.lr_nats(
            self.api, 'neutron-r', ['external_ids']))

    def test_none(self):
        self.answers = [[{'rows': [{'nat': ['set', []]}]}]]
        self.assertEqual([], impl_idl_ovn.OvsdbNbOvnIdl.lr_nats(
            self.api, 'neutron-r', ['external_ids']))

    def test_floating_ip_to_the_gateway(self):
        self.answers = [[{'count': 1}]]
        impl_idl_ovn.OvsdbNbOvnIdl.nat_centralize(self.api, self.parent)
        self.assertEqual([[{
            'op': 'update', 'table': 'NAT',
            'where': [['_uuid', '==', ['uuid', str(self.parent)]]],
            'row': {'external_mac': ['set', []],
                    'logical_port': ['set', []]}}]], self.sent)


class TestReload(_FedIdl):
    """The events of a database that comes again after a disconnection."""

    NOTIFIER = True

    def setUp(self):
        super().setUp()
        self.events = []
        watched = mock.Mock(table='Logical_Router_Port', priority=20,
                            events=('create', 'update', 'delete'))
        watched.matches.side_effect = lambda event, row, old: (
            row._table.name == watched.table)
        self.idl.notify_handler.watch_event(watched)
        mock.patch.object(
            self.idl.notify_handler.notifications, 'put',
            side_effect=lambda item: self.events.append(
                (item[1], item[2].name, getattr(item[3], '_data', None) and
                 set(item[3]._data)))).start()

    def _reload(self, *rows):
        self.events.clear()
        self.idl._Idl__clear()
        for table, uuid, columns in rows:
            self._update(table, uuid, {'initial': columns})
        self.idl.state = self.idl.IDL_S_MONITORING
        with mock.patch.object(ovs_idl.Idl, 'run'):
            self.idl.run()

    def test_only_the_difference(self):
        table = 'Logical_Router_Port'
        rows = {name: self._insert(table, name=name, networks='10.0.0.1/24')
                for name in ('same', 'changed', 'gone')}
        new = uuidlib.uuid4()
        self._reload(
            (table, rows['same'], {'name': 'same', 'networks': '10.0.0.1/24'}),
            (table, rows['changed'],
             {'name': 'changed', 'networks': '10.0.1.1/24'}),
            (table, new, {'name': 'new'}))
        self.assertCountEqual([
            ('update', 'changed', {'networks'}), ('create', 'new', None),
            ('delete', 'gone', None)], self.events)
        # And as ever from there on.
        self.events.clear()
        self._update(table, new, {'delete': None})
        self._insert(table, name='changed')
        self.assertEqual([('delete', 'new', None),
                          ('create', 'changed', None)], self.events)

    def test_reloaded_twice(self):
        # Disconnected again before all of it came.
        table = 'Logical_Router_Port'
        gone = self._insert(table, name='gone')
        kept = self._insert(table, name='kept')
        self.idl._Idl__clear()
        self._update(table, gone, {'initial': {'name': 'gone'}})
        self._reload((table, kept, {'name': 'kept'}))
        self.assertEqual([('delete', 'gone', None)], self.events)

    def test_the_lock_is_on_another_connection(self):
        self.idl._event_lock = mock.Mock(is_lock_contended=True)
        self._insert('Logical_Router_Port', name='a')
        self.assertEqual([], self.events)
        self.idl._event_lock.is_lock_contended = False
        self._insert('Logical_Router_Port', name='b')
        self.assertEqual([('create', 'b', None)], self.events)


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

    def test_to_the_leader_with_its_own_lock(self):
        event_lock = mock.Mock(has_lock=False)
        idl = impl_idl_ovn.OvnSbIdlForLb(event_lock_name='foo',
                                         event_lock=event_lock)
        self.assertEqual('tcp:127.0.0.1:6642', idl.conn_string)
        self.assertTrue(idl.leader_only)
        self.assertEqual('foo', idl.lock_name)
        self.assertIsNone(idl._event_lock)

    def test_through_relays_with_the_lock_of_the_northbound(self):
        ovn_config.cfg.CONF.set_override(
            'ovn_sb_relay_connection', ['tcp:r1:6642', 'tcp:r2:6642'],
            group='ovn')
        self.addCleanup(ovn_config.cfg.CONF.clear_override,
                        'ovn_sb_relay_connection', group='ovn')
        event_lock = mock.Mock(has_lock=True, is_lock_contended=False)
        idl = impl_idl_ovn.OvnSbIdlForLb(event_lock_name='foo',
                                         event_lock=event_lock)
        self.assertEqual('tcp:r1:6642,tcp:r2:6642', idl.conn_string)
        self.mock_gsh.assert_called_with('tcp:r1:6642,tcp:r2:6642',
                                         'OVN_Southbound')
        self.assertFalse(idl.leader_only)
        # No lock on a relay, where it would be one for each of them.
        self.assertIsNone(idl.lock_name)
        self.assertTrue(idl.holds_event_lock)
        event_lock.has_lock = False
        self.assertFalse(idl.holds_event_lock)
        event_lock.is_lock_contended = True
        with mock.patch.object(idl.notify_handler, 'notify') as notify:
            idl._dispatch('update', mock.Mock(), None)
        notify.assert_not_called()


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


class TestLbRefuseWithoutBackendsCommand(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.lb = mock.Mock(external_ids={'listener_a': '80:'},
                            options={'affinity_timeout': '10'},
                            vips={})
        self.api = mock.Mock()
        self.api.lookup.return_value = self.lb
        self.frame = mock.Mock(return_value={'10.0.0.1:80': ''})

    def _run(self):
        impl_idl_ovn.LbRefuseWithoutBackendsCommand(
            self.api, 'lb', self.frame).run_idl(mock.Mock())

    def test_sets_the_option_and_the_vips_of_the_row_at_commit(self):
        self._run()
        self.api.lookup.assert_called_once_with('Load_Balancer', 'lb')
        self.lb.verify.assert_has_calls(
            [mock.call('external_ids'), mock.call('vips')], any_order=True)
        self.frame.assert_called_once_with(self.lb, self.lb.external_ids)
        self.assertEqual({'affinity_timeout': '10', 'reject': 'true'},
                         self.lb.options)
        self.assertEqual({'10.0.0.1:80': ''}, self.lb.vips)

    def test_leaves_what_is_already_so(self):
        vips, options = {'10.0.0.1:80': ''}, {'reject': 'true'}
        self.lb.vips, self.lb.options = vips, options
        self._run()
        self.assertIs(vips, self.lb.vips)
        self.assertIs(options, self.lb.options)
