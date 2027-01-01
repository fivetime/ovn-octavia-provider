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

import fixtures

from ovn_octavia_provider import agent as ovn_agent
from ovn_octavia_provider.common import config as ovn_conf
from ovn_octavia_provider import lost_requests
from ovn_octavia_provider.ovsdb import impl_idl_ovn
from ovn_octavia_provider import rpc
from ovn_octavia_provider.tests.unit import base as ovn_base


class TestOvnProviderAgent(ovn_base.TestOvnOctaviaBase):

    def setUp(self):
        super().setUp()
        self.lock = mock.patch.object(
            impl_idl_ovn, 'OvnNbIdlForEventLock').start()
        self.server = mock.patch.object(rpc, 'start_server').start()

    def test_requests_are_taken_once_ovn_is_loaded_until_the_exit(self):
        calls = mock.Mock()
        nb = self.mock_ovn_nb_idl.return_value
        exit_event = mock.MagicMock()
        calls.attach_mock(nb.notify_handler.release, 'release')
        calls.attach_mock(self.server, 'server')
        calls.attach_mock(exit_event.wait, 'wait')
        ovn_agent.OvnProviderAgent(exit_event)
        names = [call[0] for call in calls.mock_calls]
        order = ['release', 'server', 'wait', 'server().stop',
                 'server().wait']
        self.assertEqual(order, [name for name in names if name in order])

    @mock.patch.object(ovn_agent.ovn_helper.OvnProviderHelper,
                       'finish_requests')
    def test_what_was_taken_is_finished_before_ovn_is_let_go(self, finish):
        calls = mock.Mock()
        calls.attach_mock(self.server, 'server')
        calls.attach_mock(finish, 'finish')
        calls.attach_mock(self.lock, 'lock')
        ovn_agent.OvnProviderAgent(mock.MagicMock())
        names = [call[0] for call in calls.mock_calls]
        order = ['server().wait', 'finish', 'lock().stop']
        self.assertEqual(order, [name for name in names if name in order])
        finish.assert_called_once_with(ovn_conf.get_agent_stop_timeout())

    def test_looks_for_lost_requests_with_the_lock_of_the_events(self):
        with mock.patch.object(lost_requests, 'LostRequests') as lost:
            ovn_agent.OvnProviderAgent(mock.MagicMock())
        helper, has_lock = lost.call_args.args
        self.assertIs(self.mock_ovn_sb_idl.return_value.holds_event_lock,
                      has_lock())

    def test_old_load_balancers_get_their_vips_as_the_requests_make_them(
            self):
        with mock.patch.object(
                ovn_agent.maintenance, 'DBInconsistenciesPeriodics') as fixes:
            ovn_agent.OvnProviderAgent(mock.MagicMock())
        frame = fixes.call_args.kwargs['frame_vip_ips']
        self.assertEqual('_frame_vip_ips', frame.__name__)
        self.assertIsInstance(frame.__self__,
                              ovn_agent.ovn_helper.OvnProviderHelper)

    def test_runs_without_the_message_bus(self):
        self.server.side_effect = Exception('no transport')
        ovn_agent.OvnProviderAgent(mock.MagicMock())
        self.lock.return_value.stop.assert_called_once_with()

    def _ready_file(self):
        path = os.path.join(self.useFixture(fixtures.TempDir()).path, 'ready')
        ovn_conf.register_opts()
        ovn_conf.cfg.CONF.set_override('agent_ready_file', path, group='ovn')
        self.addCleanup(ovn_conf.cfg.CONF.clear_override, 'agent_ready_file',
                        group='ovn')
        return path

    def test_ready_file_is_there_while_requests_are_taken(self):
        path = self._ready_file()
        with open(path, 'w') as stale:
            stale.write('1')
        seen = []
        self.lock.side_effect = lambda name: (
            seen.append(os.path.exists(path)) or mock.DEFAULT)
        exit_event = mock.MagicMock()
        exit_event.wait.side_effect = lambda: seen.append(
            open(path).read())
        ovn_agent.OvnProviderAgent(exit_event)
        self.assertEqual([False, str(os.getpid())], seen)
        self.assertFalse(os.path.exists(path))

    def test_no_ready_file_without_the_message_bus(self):
        path = self._ready_file()
        self.server.side_effect = Exception('no transport')
        exit_event = mock.MagicMock()
        exit_event.wait.side_effect = lambda: self.assertFalse(
            os.path.exists(path))
        ovn_agent.OvnProviderAgent(exit_event)
        exit_event.wait.assert_called_once_with()

    def test_exit(self):
        mock_exit_event = mock.MagicMock()
        mock_exit_event.is_set.side_effect = [False, False, False, False, True]
        ovn_agent.OvnProviderAgent(mock_exit_event)
        self.assertEqual(1, mock_exit_event.wait.call_count)
        self.mock_ovn_nb_idl.assert_called_once_with(
            event_lock=self.lock.return_value, notifier=True)
        self.assertEqual(1, self.mock_ovn_sb_idl.call_count)
        self.lock.return_value.stop.assert_called_once_with()

    def test_events_wait_for_both_databases(self):
        calls = mock.Mock()
        nb, sb = self.mock_ovn_nb_idl.return_value, (
            self.mock_ovn_sb_idl.return_value)
        calls.attach_mock(self.lock.return_value.start, 'lock')
        calls.attach_mock(nb.notify_handler, 'nb')
        calls.attach_mock(sb.notify_handler, 'sb')
        calls.attach_mock(sb.start, 'load_sb')
        calls.attach_mock(self.mock_ovsdb_nb_idl, 'load_nb')
        ovn_agent.OvnProviderAgent(mock.MagicMock())
        names = [call[0] for call in calls.mock_calls]
        order = ['sb.watch_events', 'sb.hold', 'nb.watch_events', 'nb.hold',
                 'sb.release', 'nb.release']
        self.assertEqual(order, [name for name in names if name in order])
        self.assertEqual('lock', names[0])
        for load in ('load_sb', 'load_nb'):
            self.assertLess(names.index('nb.hold'), names.index(load))
            self.assertLess(names.index(load), names.index('sb.release'))
        (_lrp, _lsp, _vip_fip, member_status), = (
            nb.notify_handler.watch_events.call_args.args)
        self.assertIs(sb.start.return_value, member_status.sb_api)
