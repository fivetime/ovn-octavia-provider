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

from octavia_lib.api.drivers import data_models
from oslo_serialization import jsonutils

from ovn_octavia_provider.common import constants as ovn_const
from ovn_octavia_provider import rpc
from ovn_octavia_provider.tests.unit import base as ovn_base


class TestRequests(ovn_base.TestOvnOctaviaBase):

    def setUp(self):
        super().setUp()
        self.helper = mock.Mock()
        self.endpoint = rpc.RequestEndpoint(self.helper)

    def test_an_unset_value_comes_back_unset(self):
        request = {'type': 'pool_update', 'info': {
            'id': 'p', 'session_persistence': data_models.Unset,
            'members': [{'subnet_id': data_models.Unset, 'port': 80}]}}
        sent = jsonutils.loads(jsonutils.dumps(rpc.encode([request])))
        (back,) = rpc.decode(sent)
        self.assertIsInstance(back['info']['session_persistence'],
                              data_models.UnsetType)
        self.assertIsInstance(back['info']['members'][0]['subnet_id'],
                              data_models.UnsetType)
        self.assertEqual(80, back['info']['members'][0]['port'])
        self.assertEqual('p', back['info']['id'])

    def test_sent_as_one_cast(self):
        with mock.patch.object(rpc, '_get_client') as client:
            rpc.send([{'type': 'lb_create', 'info': {'id': 'lb'}}])
        client.return_value.cast.assert_called_once_with(
            {}, 'handle', requests=[{'type': 'lb_create',
                                     'info': {'id': 'lb'}}])

    def test_requests_are_queued_in_their_order(self):
        requests = [{'type': 'lb_create', 'info': {'id': 'lb'}},
                    {'type': 'listener_create', 'info': {'id': 'l'}}]
        self.endpoint.handle({}, requests)
        self.assertEqual([mock.call(request) for request in requests],
                         self.helper.add_request.mock_calls)

    def _batch(self):
        self.endpoint.handle({}, [{
            'type': ovn_const.REQ_TYPE_MEMBER_BATCH_UPDATE,
            'info': {'pool_id': 'p', 'members': [{'id': 'm'}]}}])

    def test_a_batch_is_what_the_agent_makes_of_it(self):
        made = [{'type': 'member_create', 'info': [{'id': 'm'}]},
                {'type': 'member_delete', 'info': [{'id': 'old'}]}]
        self.helper.member_batch_requests.return_value = made
        self._batch()
        self.helper.member_batch_requests.assert_called_once_with(
            'p', [{'id': 'm'}])
        self.assertEqual([mock.call(request) for request in made],
                         self.helper.add_request.mock_calls)

    def test_a_batch_that_cannot_be_told_gives_the_pool_back(self):
        self.helper.member_batch_requests.side_effect = TypeError()
        self._batch()
        self.helper.add_request.assert_not_called()
        self.helper.fail_pool.assert_called_once_with('p')

    def test_stop_takes_what_was_acknowledged_and_not_handed_over(self):
        request = {'type': 'lb_create', 'info': {'id': 'lb'}}
        left = [mock.Mock(ctxt={}, message={'method': 'handle',
                                            'args': {'requests': [request]}}),
                mock.Mock(ctxt={}, message={'method': 'other', 'args': {}})]
        server = mock.Mock()
        server.listener._poll_style_listener.incoming = left
        calls = mock.Mock()
        calls.attach_mock(server.wait, 'wait')
        calls.attach_mock(self.helper.add_request, 'add')
        rpc.stop_server(server, self.helper)
        self.assertEqual([mock.call.wait(), mock.call.add(request)],
                         calls.mock_calls)
        self.assertEqual([], left)

    def test_stop_of_a_server_that_keeps_nothing(self):
        server = mock.Mock(listener=None)
        rpc.stop_server(server, self.helper)
        server.wait.assert_called_once_with()
        self.helper.add_request.assert_not_called()

    def test_every_agent_takes_them_under_one_name(self):
        with mock.patch.object(rpc.messaging, 'get_rpc_server') as server, \
                mock.patch.object(rpc.messaging, 'get_rpc_transport'):
            self.assertIs(server.return_value, rpc.start_server(self.helper))
        target = server.call_args.args[1]
        self.assertEqual((rpc.TOPIC, 'agent'), (target.topic, target.server))
        server.return_value.start.assert_called_once_with()
