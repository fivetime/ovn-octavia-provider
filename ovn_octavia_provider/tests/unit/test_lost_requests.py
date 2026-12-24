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

from unittest import mock

from futurist import periodics
from octavia_lib.api.drivers import data_models
from octavia_lib.common import constants
from oslo_config import cfg

from ovn_octavia_provider.common import clients
from ovn_octavia_provider.common import config as ovn_conf
from ovn_octavia_provider.common import constants as ovn_const
from ovn_octavia_provider import lost_requests
from ovn_octavia_provider.tests.unit import base as ovn_base


class TestLostRequests(ovn_base.TestOvnOctaviaBase):

    def setUp(self):
        super().setUp()
        ovn_conf.register_opts()
        cfg.CONF.set_override('requests_through_agent', True, group='ovn')
        self.addCleanup(cfg.CONF.clear_override, 'requests_through_agent',
                        group='ovn')
        self.octavia = mock.patch.object(
            clients, 'get_octavia_client').start().return_value
        self.pending = {constants.PENDING_UPDATE: [
            mock.Mock(id='lb', updated_at='10:00')]}
        self.octavia.load_balancers.side_effect = (
            lambda provider, provisioning_status:
            self.pending.get(provisioning_status, []))
        self.clock = mock.patch.object(
            lost_requests.time, 'monotonic', return_value=1000.0).start()
        self.helper = mock.Mock()
        self.helper.has_requests_of.return_value = False
        self.has_lock = True
        self.lost = lost_requests.LostRequests(self.helper,
                                               lambda: self.has_lock)
        self.driver = self.lost._driver = mock.Mock()

    def _look_after(self, seconds):
        self.clock.return_value += seconds
        self.lost.look()

    def _asked(self):
        return [call.args[0] for call in self.helper.add_request.mock_calls]

    def test_only_what_this_provider_has_and_waits(self):
        self.lost.look()
        self.assertEqual(
            [mock.call(provider='ovn', provisioning_status=status)
             for status in lost_requests.PENDING],
            self.octavia.load_balancers.mock_calls)

    def test_done_once_it_waited_long_enough_with_no_request(self):
        self.lost.look()
        self._look_after(299)
        self.assertEqual([], self._asked())
        self._look_after(1)
        self.assertEqual([{'type': ovn_const.REQ_TYPE_LB_REDO,
                           'info': {'id': 'lb'}}], self._asked())
        self.helper.has_requests_of.assert_called_once_with('lb')

    def test_done_again_only_after_as_long(self):
        self.lost.look()
        self._look_after(300)
        self._look_after(299)
        self.assertEqual(1, len(self._asked()))
        self._look_after(1)
        self.assertEqual(2, len(self._asked()))

    def test_not_while_a_request_for_it_is_here(self):
        self.helper.has_requests_of.return_value = True
        self.lost.look()
        self._look_after(300)
        self.assertEqual([], self._asked())
        self.helper.has_requests_of.return_value = False
        self._look_after(1)
        self.assertEqual(1, len(self._asked()))

    def test_a_change_since_is_another_wait(self):
        self.lost.look()
        self.pending[constants.PENDING_UPDATE][0].updated_at = '10:04'
        self._look_after(300)
        self.assertEqual([], self._asked())
        self._look_after(300)
        self.assertEqual(1, len(self._asked()))

    def test_one_that_ended_meanwhile_starts_anew(self):
        self.lost.look()
        waiting, self.pending = self.pending, {}
        self._look_after(200)
        self.pending = waiting
        self._look_after(200)
        self.assertEqual([], self._asked())

    def test_only_with_the_lock_and_from_when_it_came(self):
        self.has_lock = False
        self.lost.look()
        self._look_after(300)
        self.octavia.load_balancers.assert_not_called()
        self.has_lock = True
        self._look_after(1)
        self._look_after(299)
        self.assertEqual([], self._asked())

    def test_what_was_seen_before_the_lock_was_lost_counts_no_more(self):
        self.lost.look()
        self.has_lock = False
        self._look_after(200)
        self.has_lock = True
        self._look_after(200)
        self.assertEqual([], self._asked())

    def test_octavia_not_answering_forgets_nothing(self):
        self.lost.look()
        answer = self.octavia.load_balancers.side_effect
        self.octavia.load_balancers.side_effect = Exception('down')
        self._look_after(200)
        self.octavia.load_balancers.side_effect = answer
        self._look_after(100)
        self.assertEqual(1, len(self._asked()))

    def test_looks_when_the_api_sends_and_a_timeout_is_set(self):
        self.assertTrue(periodics.is_periodic(self.lost.redo_lost_requests))
        self.helper.handle_requests.assert_called_once_with(
            ovn_const.REQ_TYPE_LB_REDO, self.lost.redo)
        cfg.CONF.set_override('lost_request_timeout', 0, group='ovn')
        self.addCleanup(cfg.CONF.clear_override, 'lost_request_timeout',
                        group='ovn')
        self.assertFalse(hasattr(
            lost_requests.LostRequests(self.helper, lambda: True),
            'redo_lost_requests'))
        cfg.CONF.clear_override('lost_request_timeout', group='ovn')
        cfg.CONF.set_override('requests_through_agent', False, group='ovn')
        self.assertFalse(hasattr(
            lost_requests.LostRequests(self.helper, lambda: True),
            'redo_lost_requests'))

    def _tree(self, status, **children):
        response = self.octavia.get.return_value
        response.status_code = 200
        response.json.return_value = {'statuses': {'loadbalancer': dict(
            children, id='lb', provisioning_status=status)}}

    def test_nothing_for_one_that_ended_or_is_gone(self):
        self._tree(constants.ACTIVE)
        self.assertIsNone(self.lost.redo({'id': 'lb'}))
        self.octavia.get.assert_called_once_with(
            '/lbaas/loadbalancers/lb/status')
        self.octavia.get.return_value.status_code = 404
        self.assertIsNone(self.lost.redo({'id': 'lb'}))
        self._tree(constants.ERROR)
        self.assertIsNone(self.lost.redo({'id': 'lb'}))
        self.driver.provider_loadbalancer.assert_not_called()
        self.helper.lb_delete.assert_not_called()

    def test_one_being_deleted_is_deleted_with_all_it_has(self):
        self._tree(constants.PENDING_DELETE)
        self.assertEqual(self.helper.lb_delete.return_value,
                         self.lost.redo({'id': 'lb'}))
        self.helper.lb_delete.assert_called_once_with(
            {'id': 'lb', 'cascade': True})
        self.driver._ensure_loadbalancer.assert_not_called()

    def _loadbalancer(self):
        monitor = data_models.HealthMonitor(healthmonitor_id='hm',
                                            pool_id='p1')
        members = [data_models.Member(member_id=member_id, pool_id='p1')
                   for member_id in ('m1', 'm2')]
        gone = data_models.Pool(
            pool_id='p2', healthmonitor=data_models.HealthMonitor(
                healthmonitor_id='hm2', pool_id='p2'),
            members=[data_models.Member(member_id='m3', pool_id='p2')])
        loadbalancer = data_models.LoadBalancer(
            loadbalancer_id='lb',
            listeners=[data_models.Listener(listener_id='l1'),
                       data_models.Listener(listener_id='l2')],
            pools=[data_models.Pool(pool_id='p1', healthmonitor=monitor,
                                    members=members), gone])
        self.driver.provider_loadbalancer.return_value = loadbalancer
        return loadbalancer

    def test_made_as_octavia_has_it_and_what_waited_is_active(self):
        loadbalancer = self._loadbalancer()
        pool = {'id': 'p1', 'provisioning_status': constants.PENDING_UPDATE,
                'members': [
                    {'id': 'm1', 'provisioning_status': constants.ACTIVE},
                    {'id': 'm2',
                     'provisioning_status': constants.PENDING_CREATE}],
                'health_monitor': {
                    'id': 'hm',
                    'provisioning_status': constants.PENDING_UPDATE}}
        self._tree(constants.PENDING_UPDATE, pools=[pool], listeners=[
            {'id': 'l1', 'provisioning_status': constants.PENDING_UPDATE,
             'pools': [pool]},
            {'id': 'l2', 'provisioning_status': constants.ACTIVE}])
        active = constants.ACTIVE
        self.assertEqual(
            {'loadbalancers': [{'id': 'lb', 'provisioning_status': active}],
             'pools': [{'id': 'p1', 'provisioning_status': active}],
             'members': [{'id': 'm2', 'provisioning_status': active}],
             'healthmonitors': [{'id': 'hm', 'provisioning_status': active}],
             'listeners': [{'id': 'l1', 'provisioning_status': active}]},
            self.lost.redo({'id': 'lb'}))
        self.driver.provider_loadbalancer.assert_called_once_with('lb')
        self.driver._ensure_loadbalancer.assert_called_once_with(loadbalancer)
        for delete in ('health_monitor_delete', 'member_delete',
                       'listener_delete', 'pool_delete'):
            getattr(self.driver, delete).assert_not_called()

    def test_one_that_cannot_be_made_is_an_error_with_what_waited(self):
        # Its VIP port was gone: said active, it was done with no port.
        self._loadbalancer()
        self._tree(constants.PENDING_CREATE, listeners=[
            {'id': 'l1', 'provisioning_status': constants.PENDING_CREATE},
            {'id': 'l2', 'provisioning_status': constants.PENDING_DELETE}])
        self.driver._ensure_loadbalancer.return_value = {'loadbalancers': [
            {'id': 'lb', 'provisioning_status': constants.ERROR}]}
        error = constants.ERROR
        self.assertEqual(
            {'loadbalancers': [{'id': 'lb', 'provisioning_status': error}],
             'listeners': [{'id': 'l1', 'provisioning_status': error}]},
            self.lost.redo({'id': 'lb'}))
        self.driver.listener_delete.assert_not_called()

    def test_what_was_being_deleted_is_asked_for_again(self):
        loadbalancer = self._loadbalancer()
        deleted = constants.PENDING_DELETE
        self._tree(constants.PENDING_UPDATE, listeners=[
            {'id': 'l1', 'provisioning_status': constants.ACTIVE},
            {'id': 'l2', 'provisioning_status': deleted}], pools=[
            {'id': 'p1', 'provisioning_status': constants.PENDING_UPDATE,
             'members': [{'id': 'm1', 'provisioning_status': deleted},
                         {'id': 'm2', 'provisioning_status': 'ACTIVE'}],
             'health_monitor': {'id': 'hm', 'provisioning_status': deleted}},
            {'id': 'p2', 'provisioning_status': deleted,
             'members': [{'id': 'm3', 'provisioning_status': deleted}],
             'health_monitor': {'id': 'hm2',
                                'provisioning_status': deleted}}])
        status = self.lost.redo({'id': 'lb'})
        self.assertEqual({'loadbalancers', 'pools'}, set(status))
        self.assertEqual(['p1'], [pool['id'] for pool in status['pools']])
        first, second = loadbalancer.pools
        # A pool goes with its members and its health monitor.
        self.assertEqual(
            [mock.call.health_monitor_delete(first.healthmonitor),
             mock.call.member_delete(first.members[0]),
             mock.call.listener_delete(loadbalancer.listeners[1]),
             mock.call.pool_delete(second)],
            [call for call in self.driver.mock_calls
             if call[0].endswith('_delete')])

    def test_a_deletion_that_cannot_be_asked_holds_up_no_other(self):
        loadbalancer = self._loadbalancer()
        deleted = constants.PENDING_DELETE
        self.driver.member_delete.side_effect = Exception('no subnet')
        self._tree(constants.PENDING_UPDATE, listeners=[
            {'id': 'l1', 'provisioning_status': deleted}], pools=[
            {'id': 'p1', 'provisioning_status': constants.PENDING_UPDATE,
             'members': [{'id': 'm1', 'provisioning_status': deleted}]}])
        self.lost.redo({'id': 'lb'})
        self.driver.listener_delete.assert_called_once_with(
            loadbalancer.listeners[0])
