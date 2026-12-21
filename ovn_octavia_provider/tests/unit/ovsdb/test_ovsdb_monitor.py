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

import gc
from unittest import mock

from oslo_config import cfg
import testscenarios

from ovn_octavia_provider.ovsdb import ovsdb_monitor
from ovn_octavia_provider.tests.unit import base as base_test


OPTS = ('ovn_nb_private_key', 'ovn_nb_certificate',
        'ovn_nb_ca_cert', 'ovn_sb_private_key',
        'ovn_sb_certificate', 'ovn_sb_ca_cert')


class TestOvsdbMonitor(testscenarios.WithScenarios,
                       base_test.TestOvnOctaviaBase):

    scenarios = [
        ('OVN_Northbound', {'schema': 'OVN_Northbound',
                            'private_key': 'ovn_nb_private_key',
                            'certificate': 'ovn_nb_certificate',
                            'ca_cert': 'ovn_nb_ca_cert'}),
        ('OVN_Southbound', {'schema': 'OVN_Southbound',
                            'private_key': 'ovn_sb_private_key',
                            'certificate': 'ovn_sb_certificate',
                            'ca_cert': 'ovn_sb_ca_cert'})
    ]

    def setUp(self):
        super().setUp()
        self._register_opts()
        self.mock_os_path = mock.patch('os.path.exists').start()
        self.mock_stream = mock.patch.object(ovsdb_monitor, 'Stream').start()

    @staticmethod
    def _register_opts():
        for opt in OPTS:
            try:
                cfg.CONF.register_opt(cfg.StrOpt(opt), group='ovn')
            except cfg.DuplicateOptError:
                pass

    def test_set_ssl(self):
        cfg.CONF.set_override(self.private_key, 'key', group='ovn')
        cfg.CONF.set_override(self.certificate, 'cert', group='ovn')
        cfg.CONF.set_override(self.ca_cert, 'ca-cert', group='ovn')
        self.mock_os_path.return_value = True
        ovsdb_monitor.check_and_set_ssl_files(self.schema)
        self.mock_stream.ssl_set_private_key_file.assert_called_with('key')
        self.mock_stream.ssl_set_certificate_file.assert_called_with('cert')
        self.mock_stream.ssl_set_ca_cert_file.assert_called_with('ca-cert')

    def test_no_key_and_certs(self):
        cfg.CONF.set_override(self.private_key, '', group='ovn')
        cfg.CONF.set_override(self.certificate, '', group='ovn')
        cfg.CONF.set_override(self.ca_cert, '', group='ovn')
        self.mock_os_path.return_value = False
        ovsdb_monitor.check_and_set_ssl_files(self.schema)
        self.mock_stream.ssl_set_private_key_file.assert_not_called()
        self.mock_stream.ssl_set_certificate_file.assert_not_called()
        self.mock_stream.ssl_set_ca_cert_file.assert_not_called()

    def test_no_nonexisting_files(self):
        cfg.CONF.set_override(self.private_key, 'key', group='ovn')
        cfg.CONF.set_override(self.certificate, 'cert', group='ovn')
        cfg.CONF.set_override(self.ca_cert, 'ca-cert', group='ovn')
        self.mock_os_path.return_value = False

        with self.assertLogs():
            ovsdb_monitor.check_and_set_ssl_files(self.schema)

        self.mock_stream.ssl_set_private_key_file.assert_not_called()
        self.mock_stream.ssl_set_certificate_file.assert_not_called()
        self.mock_stream.ssl_set_ca_cert_file.assert_not_called()


class TestHeldEvents(base_test.TestOvnOctaviaBase):

    def setUp(self):
        super().setUp()
        self.handler = ovsdb_monitor.OvnDbNotifyHandler(None)
        self.put = mock.patch.object(
            self.handler.notifications, 'put').start()
        self.frozen = mock.patch.object(
            ovsdb_monitor.idlutils, 'frozen_row',
            side_effect=lambda row: mock.Mock(is_copy_of=row.name)).start()
        self.event = mock.Mock(table='t', priority=20,
                               events=('create', 'update'))
        self.event.matches.side_effect = lambda event, row, old: (
            event in self.event.events and row.name != 'other')
        self.handler.watch_event(self.event)

    def notify(self, event, name, table='t'):
        row = mock.Mock(_table=mock.Mock())
        row.name, row._table.name = name, table
        self.handler.notify(event, row)

    def passed(self):
        return [(call.args[0][1], call.args[0][2].is_copy_of)
                for call in self.put.call_args_list]

    def test_in_order(self):
        self.handler.hold()
        for event, name in (('create', 'a'), ('update', 'b'),
                            ('create', 'other'), ('delete', 'a')):
            self.notify(event, name)
        self.assertEqual([], self.passed())
        self.handler.release(lambda row: False)
        self.notify('create', 'c')
        self.assertEqual([('create', 'a'), ('update', 'b'), ('create', 'c')],
                         self.passed())

    def test_settled(self):
        self.handler.hold()
        for event, name in (('create', 'a'), ('create', 'b'),
                            ('update', 'a')):
            self.notify(event, name)
        # A new row is for what it holds in the end, the others are not.
        self.assertEqual(1, self.frozen.call_count)
        self.assertEqual(1, self.event.matches.call_count)
        self.handler.release(lambda row: row.name == 'a')
        self.assertEqual([('create', 'b'), ('update', 'a')], self.passed())

    def test_new_rows_for_no_event(self):
        self.event.events = ('update',)
        self.handler.hold()
        self.notify('create', 'a')
        self.notify('create', 'a', table='another')
        self.assertEqual([], self.handler._held)
        self.handler.release(self.fail)

    def test_events_during_the_release(self):
        self.handler.hold()
        self.notify('create', 'a')
        self.notify('create', 'b')

        def settled(row):
            if row.name == 'a':
                self.notify('update', 'c')
            return False
        self.handler.release(settled)
        self.assertEqual([('create', 'a'), ('create', 'b'), ('update', 'c')],
                         self.passed())

    def test_a_row_that_cannot_be_read(self):
        self.handler.hold()
        for name in ('a', 'b'):
            self.notify('create', name)
        self.handler.release(mock.Mock(side_effect=[AssertionError, False]))
        self.assertEqual([('create', 'b')], self.passed())

    def test_only_what_is_for_an_event_is_copied(self):
        self.notify('create', 'other')
        self.frozen.assert_not_called()
        self.put.assert_not_called()


class TestNoGarbageCollection(base_test.TestOvnOctaviaBase):

    def setUp(self):
        super().setUp()
        self.addCleanup(gc.enable)
        gc.enable()
        self.passes = mock.Mock()
        for name in 'freeze', 'unfreeze', 'collect':
            mock.patch.object(gc, name, getattr(self.passes, name)).start()
        self.no_gc = ovsdb_monitor._NoGarbageCollection()
        mock.patch.object(ovsdb_monitor, 'NO_GC', self.no_gc).start()

    def test_until_the_last_connection_is_loaded(self):
        self.no_gc.start()
        self.no_gc.start()
        self.no_gc.stop()
        self.assertFalse(gc.isenabled())
        self.no_gc.stop()
        self.assertTrue(gc.isenabled())

    def test_what_was_loaded_is_set_aside(self):
        self.no_gc.start()
        self.no_gc.start()
        self.no_gc.stop()
        self.assertEqual([], self.passes.mock_calls)
        self.no_gc.stop()
        self.assertEqual([mock.call.freeze()], self.passes.mock_calls)

    def test_a_pass_for_what_a_copy_that_loads_again_leaves(self):
        self.no_gc.start()
        self.no_gc.stop()
        self.passes.reset_mock()
        self.no_gc.start()
        self.assertEqual([], self.passes.mock_calls)
        self.no_gc.stop()
        self.assertEqual(
            [mock.call.unfreeze(), mock.call.collect(), mock.call.freeze()],
            self.passes.mock_calls)

    def test_left_off_when_it_was(self):
        gc.disable()
        self.no_gc.start()
        self.no_gc.stop()
        self.assertFalse(gc.isenabled())

    def test_a_load(self):
        class Idl(ovsdb_monitor.OvnIdl):
            def post_connect(self):
                pass
        with mock.patch.object(ovsdb_monitor.connection.OvsdbIdl, '__init__'):
            idl = Idl(None, None, None, notifier=False)
        idl.state, seen = None, []

        def run(idl):
            seen.append('on' if gc.isenabled() else 'off')
            if len(seen) == 2:
                idl.state = idl.IDL_S_MONITORING
            if len(seen) == 4:
                raise ValueError
        with mock.patch.object(ovsdb_monitor.connection.OvsdbIdl, 'run',
                               autospec=True, side_effect=run):
            for _ in range(3):
                idl.run()
                self.assertTrue(gc.isenabled())
            idl._loading = True
            self.assertRaises(ValueError, idl.run)
        self.assertEqual('off off on off'.split(), seen)
        self.assertTrue(gc.isenabled())
