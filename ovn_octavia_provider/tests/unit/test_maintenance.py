
# Copyright 2023 Red Hat, Inc.
# All Rights Reserved.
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
from unittest import mock

from futurist import periodics
from neutron_lib import constants as n_const

from ovn_octavia_provider.common import config as ovn_conf
from ovn_octavia_provider.common import constants as ovn_const
from ovn_octavia_provider import maintenance
from ovn_octavia_provider.tests.unit import base as ovn_base
from ovn_octavia_provider.tests.unit import fakes


class TestDBInconsistenciesPeriodics(ovn_base.TestOvnOctaviaBase):

    def setUp(self):
        ovn_conf.register_opts()
        super(TestDBInconsistenciesPeriodics, self).setUp()
        self.maint = maintenance.DBInconsistenciesPeriodics(mock.Mock())
        self.ovn_nbdb_api = mock.patch.object(self.maint, 'ovn_nbdb_api')
        self.ovn_nbdb_api.start()

    def _nb_global(self, external_ids):
        row = mock.Mock(uuid='nb-global', external_ids=external_ids)
        self.maint.ovn_nbdb_api.db_list_rows.side_effect = lambda table: (
            mock.Mock(**{'execute.return_value': [row]}))

    def test_done(self):
        key = ovn_const.OVN_MAINTENANCE_KEY_PREFIX + 'task'
        self._nb_global({key: 'done'})
        self.assertTrue(self.maint._done('task'))
        self.assertFalse(self.maint._done('other'))
        self._nb_global({key: 'started'})
        self.assertFalse(self.maint._done('task'))
        self.maint.ovn_nbdb_api.db_list_rows.assert_called_with('NB_Global')

    def test_mark_done(self):
        self._nb_global({})
        self.maint._mark_done('task')
        self.maint.ovn_nbdb_api.db_set.assert_called_once_with(
            'NB_Global', 'nb-global', ('external_ids', {
                ovn_const.OVN_MAINTENANCE_KEY_PREFIX + 'task': 'done'}))

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_one_off_tasks_done_before(self, net_cli):
        for task in (self.maint.change_device_owner_lb_hm_ports,
                     self.maint.add_device_owner_lb_vip_ports):
            with mock.patch.object(self.maint, '_done', return_value=True):
                self.assertRaises(periodics.NeverAgain, task)
        net_cli.assert_not_called()

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_one_off_tasks_record_they_are_done(self, net_cli):
        net_cli.return_value.ports.return_value = []
        self.maint.ovn_nbdb_api.db_list_rows.return_value.\
            execute.return_value = []
        for task, name in (
                (self.maint.change_device_owner_lb_hm_ports, 'hm-port-owner'),
                (self.maint.add_device_owner_lb_vip_ports, 'vip-port-owner')):
            with mock.patch.object(self.maint, '_done', return_value=False), \
                    mock.patch.object(self.maint, '_mark_done') as mark:
                self.assertRaises(periodics.NeverAgain, task)
            mark.assert_called_once_with(name)

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_change_device_owner_lb_hm_ports(self, net_cli):
        ovn_lb_hm_ports = [
            fakes.FakePort.create_one_port(
                attrs={
                    'id': 'foo',
                    'device_owner': n_const.DEVICE_OWNER_DISTRIBUTED,
                    'name': 'ovn-metadata-foo'}),
            fakes.FakePort.create_one_port(
                attrs={
                    'id': 'foo1',
                    'device_owner': n_const.DEVICE_OWNER_DISTRIBUTED,
                    'name': 'ovn-lb-hm-foo1'}),
            fakes.FakePort.create_one_port(
                attrs={
                    'id': 'foo2',
                    'device_owner': n_const.DEVICE_OWNER_DISTRIBUTED,
                    'name': 'ovn-lb-hm-foo2'})]

        net_cli.return_value.ports.return_value = ovn_lb_hm_ports
        self.assertRaises(periodics.NeverAgain,
                          self.maint.change_device_owner_lb_hm_ports)
        expected_dict_1 = {
            'device_owner': ovn_const.OVN_LB_HM_PORT_DISTRIBUTED,
            'device_id': 'ovn-lb-hm-foo1',
        }
        expected_dict_2 = {
            'device_owner': ovn_const.OVN_LB_HM_PORT_DISTRIBUTED,
            'device_id': 'ovn-lb-hm-foo2',
        }
        expected_call = [
            mock.call(),
            mock.call().ports(device_owner=n_const.DEVICE_OWNER_DISTRIBUTED),
            mock.call().update_port('foo1', **expected_dict_1),
            mock.call().update_port('foo2', **expected_dict_2)]
        net_cli.assert_has_calls(expected_call)
        self.maint.ovn_nbdb_api.ls_ports.assert_called_once_with(
            f'neutron-{ovn_lb_hm_ports[1].network_id}', ['name', 'type'])

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_change_device_owner_lb_hm_ports_neutron_version_doesnt_match(
            self, net_cli):
        ovn_lb_hm_ports = [
            fakes.FakePort.create_one_port(
                attrs={
                    'id': 'foo',
                    'device_owner': n_const.DEVICE_OWNER_DISTRIBUTED,
                    'name': 'ovn-metadata-foo'}),
            fakes.FakePort.create_one_port(
                attrs={
                    'id': 'foo1',
                    'device_owner': n_const.DEVICE_OWNER_DISTRIBUTED,
                    'name': 'ovn-lb-hm-foo1'}),
            fakes.FakePort.create_one_port(
                attrs={
                    'id': 'foo2',
                    'device_owner': n_const.DEVICE_OWNER_DISTRIBUTED,
                    'name': 'ovn-lb-hm-foo2'})]

        net_cli.return_value.ports.return_value = ovn_lb_hm_ports
        self.maint.ovn_nbdb_api.ls_ports.return_value = [
            {'name': 'other', 'type': 'localport'},
            {'name': 'foo1', 'type': 'foo'}]
        self.maint.change_device_owner_lb_hm_ports()
        expected_dict_change = {
            'device_owner': ovn_const.OVN_LB_HM_PORT_DISTRIBUTED,
            'device_id': 'ovn-lb-hm-foo1',
        }
        expected_dict_rollback = {
            'device_owner': n_const.DEVICE_OWNER_DISTRIBUTED,
            'device_id': '',
        }
        expected_call = [
            mock.call(),
            mock.call().ports(device_owner=n_const.DEVICE_OWNER_DISTRIBUTED),
            mock.call().update_port('foo1', **expected_dict_change),
            mock.call().update_port('foo1', **expected_dict_rollback)]
        net_cli.assert_has_calls(expected_call)
        self.maint.ovn_nbdb_api.ls_ports.assert_called_once_with(
            f'neutron-{ovn_lb_hm_ports[1].network_id}', ['name', 'type'])

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_change_device_owner_lb_hm_ports_no_ports_to_change(self, net_cli):
        ovn_lb_hm_ports = []
        net_cli.return_value.ports.return_value = ovn_lb_hm_ports

        self.assertRaises(periodics.NeverAgain,
                          self.maint.change_device_owner_lb_hm_ports)
        expected_call = [
            mock.call(),
            mock.call().ports(device_owner=n_const.DEVICE_OWNER_DISTRIBUTED),
        ]
        net_cli.assert_has_calls(expected_call)
        self.maint.ovn_nbdb_api.ls_ports.assert_not_called()

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_add_device_owner_lb_vip_ports(self, net_cli):
        legacy_lb_id = 'lb-uuid-legacy'
        protected_lb_id = 'lb-uuid-protected'
        addit_port_id = 'addit-port-uuid'
        ovn_lbs = [
            fakes.FakeOVNLB.create_one_lb(
                attrs={
                    'uuid': 'ovn-lb-uuid-legacy',
                    'name': legacy_lb_id,
                    'external_ids': {
                        ovn_const.LB_EXT_IDS_VIP_PORT_ID_KEY:
                            'vip-port-legacy',
                        ovn_const.LB_EXT_IDS_ADDIT_VIP_PORT_ID_KEY:
                            addit_port_id,
                    }}),
            fakes.FakeOVNLB.create_one_lb(
                attrs={
                    'uuid': 'ovn-lb-uuid-protected',
                    'name': protected_lb_id,
                    'external_ids': {
                        ovn_const.LB_EXT_IDS_VIP_PORT_ID_KEY:
                            'vip-port-protected',
                    }}),
        ]
        self.maint.ovn_nbdb_api.db_list_rows.return_value.\
            execute.return_value = ovn_lbs

        legacy_vip = fakes.FakePort.create_one_port(
            attrs={'id': 'vip-port-legacy',
                   'name': '%s%s' % (ovn_const.LB_VIP_PORT_PREFIX,
                                     legacy_lb_id),
                   'device_owner': '',
                   'device_id': ''})
        legacy_addit = fakes.FakePort.create_one_port(
            attrs={'id': addit_port_id,
                   'name': '%s1-%s' % (ovn_const.LB_VIP_ADDIT_PORT_PREFIX,
                                       legacy_lb_id),
                   'device_owner': '',
                   'device_id': ''})
        protected_vip = fakes.FakePort.create_one_port(
            attrs={'id': 'vip-port-protected',
                   'name': '%s%s' % (ovn_const.LB_VIP_PORT_PREFIX,
                                     protected_lb_id),
                   'device_owner': ovn_const.OVN_LB_VIP_PORT,
                   'device_id': 'lb-%s' % protected_lb_id})

        net_cli.return_value.get_port.side_effect = [
            legacy_vip, legacy_addit, protected_vip]

        self.assertRaises(periodics.NeverAgain,
                          self.maint.add_device_owner_lb_vip_ports)

        expected_owner = ovn_const.OVN_LB_VIP_PORT
        expected_calls = [
            mock.call('vip-port-legacy',
                      device_owner=expected_owner,
                      device_id='lb-%s' % legacy_lb_id),
            mock.call(addit_port_id,
                      device_owner=expected_owner,
                      device_id='lb-%s' % legacy_lb_id),
        ]
        net_cli.return_value.update_port.assert_has_calls(expected_calls)
        self.assertEqual(2, net_cli.return_value.update_port.call_count)

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_add_device_owner_lb_vip_ports_skips_hijacked(self, net_cli):
        lb_id = 'lb-uuid-hijacked'
        ovn_lbs = [
            fakes.FakeOVNLB.create_one_lb(
                attrs={
                    'uuid': 'ovn-lb-uuid-hijacked',
                    'name': lb_id,
                    'external_ids': {
                        ovn_const.LB_EXT_IDS_VIP_PORT_ID_KEY:
                            'vip-port-hijacked',
                    }}),
        ]
        self.maint.ovn_nbdb_api.db_list_rows.return_value.\
            execute.return_value = ovn_lbs

        hijacked = fakes.FakePort.create_one_port(
            attrs={'id': 'vip-port-hijacked',
                   'name': '%s%s' % (ovn_const.LB_VIP_PORT_PREFIX, lb_id),
                   'device_owner': 'compute:nova',
                   'device_id': 'some-instance-uuid'})
        net_cli.return_value.get_port.return_value = hijacked

        self.assertRaises(periodics.NeverAgain,
                          self.maint.add_device_owner_lb_vip_ports)

        net_cli.return_value.update_port.assert_not_called()

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_add_device_owner_lb_vip_ports_skips_user_port(self, net_cli):
        lb_id = 'lb-uuid-user-port'
        ovn_lbs = [
            fakes.FakeOVNLB.create_one_lb(
                attrs={
                    'uuid': 'ovn-lb-uuid-user-port',
                    'name': lb_id,
                    'external_ids': {
                        ovn_const.LB_EXT_IDS_VIP_PORT_ID_KEY:
                            'vip-port-user',
                    }}),
        ]
        self.maint.ovn_nbdb_api.db_list_rows.return_value.\
            execute.return_value = ovn_lbs

        user_port = fakes.FakePort.create_one_port(
            attrs={'id': 'vip-port-user',
                   'name': 'my-custom-vip-port',
                   'device_owner': '',
                   'device_id': ''})
        net_cli.return_value.get_port.return_value = user_port

        self.assertRaises(periodics.NeverAgain,
                          self.maint.add_device_owner_lb_vip_ports)

        net_cli.return_value.update_port.assert_not_called()

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_add_device_owner_lb_vip_ports_no_lbs(self, net_cli):
        self.maint.ovn_nbdb_api.db_list_rows.return_value.\
            execute.return_value = []

        self.assertRaises(periodics.NeverAgain,
                          self.maint.add_device_owner_lb_vip_ports)

        net_cli.return_value.get_port.assert_not_called()
        net_cli.return_value.update_port.assert_not_called()

    def _refusing(self, done=False):
        frame = mock.Mock()
        self.maint = maintenance.DBInconsistenciesPeriodics(
            mock.Mock(), frame_vip_ips=frame)
        mock.patch.object(self.maint, '_done', return_value=done).start()
        mock.patch.object(self.maint, '_mark_done').start()
        self.addCleanup(mock.patch.stopall)
        return frame

    def test_refuse_vips_without_backends(self):
        frame = self._refusing()
        ours = mock.Mock(uuid='ours', external_ids={
            ovn_const.LB_EXT_IDS_VIP_KEY: '10.0.0.1'})
        ours.name = 'lb'
        # Neutron's port forwardings and the other provider's rows.
        other = mock.Mock(uuid='other', external_ids={})
        other.name = 'pf-floating-ip'
        self.maint.ovn_nbdb_api.db_list_rows.return_value.\
            execute.return_value = [ours, other]

        self.assertRaises(periodics.NeverAgain,
                          self.maint.refuse_vips_without_backends)

        nb = self.maint.ovn_nbdb_api
        nb.lb_refuse_without_backends.assert_called_once_with('ours', frame)
        nb.lb_refuse_without_backends.return_value.execute.\
            assert_called_once_with(check_error=True)
        self.maint._mark_done.assert_called_once_with(
            'refuse-without-backends')

    def test_refuse_vips_without_backends_one_failing(self):
        # Another agent may have deleted it meanwhile; the rest goes on.
        self._refusing()
        rows = []
        for uuid in ('gone', 'here'):
            row = mock.Mock(uuid=uuid, external_ids={
                ovn_const.LB_EXT_IDS_VIP_KEY: '10.0.0.1'})
            row.name = uuid
            rows.append(row)
        nb = self.maint.ovn_nbdb_api
        nb.db_list_rows.return_value.execute.return_value = rows
        nb.lb_refuse_without_backends.return_value.execute.side_effect = [
            RuntimeError('gone'), None]

        self.assertRaises(periodics.NeverAgain,
                          self.maint.refuse_vips_without_backends)

        self.assertEqual(2, nb.lb_refuse_without_backends.call_count)
        self.maint._mark_done.assert_called_once_with(
            'refuse-without-backends')

    def test_refuse_vips_without_backends_done(self):
        self._refusing(done=True)
        self.assertRaises(periodics.NeverAgain,
                          self.maint.refuse_vips_without_backends)
        self.maint.ovn_nbdb_api.db_list_rows.assert_not_called()

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_check_vip_ports(self, net_cli):
        def row(name, port=None, *additional):
            row = mock.Mock(external_ids={
                ovn_const.LB_EXT_IDS_VIP_PORT_ID_KEY: port,
                ovn_const.LB_EXT_IDS_ADDIT_VIP_PORT_ID_KEY:
                    ','.join(additional)})
            row.name = name
            return row
        rows = {'Logical_Switch_Port': [row('known')],
                'Load_Balancer': [row('a', 'known'),
                                  row('b', 'known', 'bare', 'new'),
                                  row('c', 'of-a-user')]}
        self.maint.ovn_nbdb_api.db_list_rows.side_effect = lambda table: (
            mock.Mock(**{'execute.return_value': rows[table]}))
        ports = {}
        for port_id, owner, device, prefix in (
                ('bare', '', '', ovn_const.LB_VIP_ADDIT_PORT_PREFIX),
                ('new', ovn_const.OVN_LB_VIP_PORT, 'lb-b',
                 ovn_const.LB_VIP_ADDIT_PORT_PREFIX),
                ('of-a-user', '', '', 'mine')):
            ports[port_id] = mock.Mock(id=port_id, device_owner=owner,
                                       device_id=device)
            ports[port_id].name = prefix
        net_cli.return_value.get_port.side_effect = ports.get
        for _ in range(2):
            self.maint.check_vip_ports()
        net_cli.return_value.update_port.assert_called_with(
            'bare', device_owner=ovn_const.OVN_LB_VIP_PORT, device_id='lb-b')
        # One that a user made is asked about once.
        self.assertEqual(
            ['bare', 'new', 'of-a-user', 'bare', 'new'],
            [call.args[0] for call in
             net_cli.return_value.get_port.call_args_list])

    def test_format_ip_port_mappings_ipv6_no_ip_port_mappings_to_change(self):
        self.maint.ovn_nbdb_api.db_find_rows.return_value.\
            execute.return_value = []

        self.assertRaises(periodics.NeverAgain,
                          self.maint.format_ip_port_mappings_ipv6)
        self.maint.ovn_nbdb_api.db_clear.assert_not_called()
        self.maint.ovn_nbdb_api.db_set.assert_not_called()

    @mock.patch('ovn_octavia_provider.common.clients.get_neutron_client')
    def test_format_ip_port_mappings_ipv6(self, net_cli):
        ovn_lbs = [
            fakes.FakeOVNLB.create_one_lb(
                attrs={
                    'uuid': 'foo1',
                    'ip_port_mappings': {
                        'fda2:918e:5869:0:f816:3eff:fe64:adf7':
                            'f2b97caf-da62-4db9-91da-bc11f2ac3934:'
                            'fda2:918e:5869:0:f816:3eff:fe81:61d0',
                        'fda2:918e:5869:0:f816:3eff:fe64:adf8':
                            'f2b97caf-da62-4db9-91da-bc11f2ac3935:'
                            'fda2:918e:5869:0:f816:3eff:fe81:61d0'}}),
            fakes.FakeOVNLB.create_one_lb(
                attrs={
                    'uuid': 'foo2',
                    'ip_port_mappings': {
                        '192.168.1.50':
                            'f2b97caf-da62-4db9-91da-bc11f2ac3934:'
                            '192.168.1.3'}}),
            fakes.FakeOVNLB.create_one_lb(
                attrs={
                    'uuid': 'foo3',
                    'ip_port_mappings': {
                        '[fda2:918e:5869:0:f816:3eff:fe64:adf7]':
                            'f2b97caf-da62-4db9-91da-bc11f2ac3934:'
                            '[fda2:918e:5869:0:f816:3eff:fe81:61d0]'}}),
        ]

        self.maint.ovn_nbdb_api.db_find_rows.return_value.\
            execute.return_value = ovn_lbs
        self.assertRaises(periodics.NeverAgain,
                          self.maint.format_ip_port_mappings_ipv6)
        mapping1 = {
            '[fda2:918e:5869:0:f816:3eff:fe64:adf7]':
                'f2b97caf-da62-4db9-91da-bc11f2ac3934:'
                '[fda2:918e:5869:0:f816:3eff:fe81:61d0]',
            '[fda2:918e:5869:0:f816:3eff:fe64:adf8]':
                'f2b97caf-da62-4db9-91da-bc11f2ac3935:'
                '[fda2:918e:5869:0:f816:3eff:fe81:61d0]'}
        self.maint.ovn_nbdb_api.db_clear.assert_called_once_with(
            'Load_Balancer', 'foo1', 'ip_port_mappings')
        self.maint.ovn_nbdb_api.db_set.assert_called_once_with(
            'Load_Balancer', 'foo1', ('ip_port_mappings', mapping1))


class TestDeadChassisPeriodics(ovn_base.TestOvnOctaviaBase):

    def setUp(self):
        ovn_conf.register_opts()
        super().setUp()
        self.helper = mock.Mock()
        self.sb_idl = mock.Mock(holds_event_lock=True)
        self.sb_api = mock.Mock()
        self.neutron = mock.patch(
            'ovn_octavia_provider.common.clients.get_neutron_client').start()
        self.maint = maintenance.DeadChassisPeriodics(
            self.helper, self.sb_idl, self.sb_api)

    @staticmethod
    def _agent(agent_id, alive, chassis_name=None):
        configuration = {'chassis_name': chassis_name} if chassis_name else {}
        return mock.Mock(id=agent_id, is_alive=alive,
                         configuration=configuration)

    def test_dead_chassis_are_handed_over(self):
        self.neutron.return_value.agents.return_value = iter([
            self._agent('a-1', True, 'ch-1'),
            self._agent('a-2', False, 'ch-2'),
            self._agent('ch-3', False)])
        self.maint.offline_dead_chassis_monitors()
        self.neutron.return_value.agents.assert_called_once_with(
            binary='ovn-controller')
        self.helper.offline_dead_chassis_monitors.assert_called_once_with(
            self.sb_api, {'ch-2', 'ch-3'}, 3)

    def test_only_the_lock_holder_acts(self):
        self.sb_idl.holds_event_lock = False
        self.maint.offline_dead_chassis_monitors()
        self.neutron.assert_not_called()
        self.helper.offline_dead_chassis_monitors.assert_not_called()

    def test_neutron_unreachable_changes_nothing(self):
        self.neutron.return_value.agents.side_effect = Exception('down')
        self.maint.offline_dead_chassis_monitors()
        self.helper.offline_dead_chassis_monitors.assert_not_called()

    def test_a_failure_does_not_stop_the_periodic(self):
        self.neutron.return_value.agents.return_value = []
        self.helper.offline_dead_chassis_monitors.side_effect = Exception()
        self.maint.offline_dead_chassis_monitors()

    def test_runs_at_the_configured_interval(self):
        self.assertTrue(periodics.is_periodic(
            self.maint.offline_dead_chassis_monitors))
        self.assertEqual(
            40, self.maint.offline_dead_chassis_monitors._periodic_spacing)

    def test_an_interval_of_zero_disables_it(self):
        ovn_conf.cfg.CONF.set_override(
            'dead_chassis_check_interval', 0, group='ovn')
        self.addCleanup(ovn_conf.cfg.CONF.clear_override,
                        'dead_chassis_check_interval', group='ovn')
        maint = maintenance.DeadChassisPeriodics(
            self.helper, self.sb_idl, self.sb_api)
        self.assertFalse(hasattr(maint, 'offline_dead_chassis_monitors'))
