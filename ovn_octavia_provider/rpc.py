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

"""The requests of the API, sent to the agents that have a copy of OVN.

A process of the API serves a few requests a minute and would hold a copy of
the Northbound for each of its workers. What a call of the driver asks for
goes as one message instead, and one of the agents does it.
"""

import threading

from octavia_lib.api.drivers import data_models as o_datamodels
from octavia_lib.common import constants
from oslo_config import cfg
from oslo_log import log as logging
import oslo_messaging as messaging

from ovn_octavia_provider.common import constants as ovn_const

LOG = logging.getLogger(__name__)

TOPIC = 'ovn_octavia_provider_requests'
VERSION = '1.0'
# One name for every agent. A message is for whichever takes it and none is
# ever for one of them, and a queue named after an agent stayed behind with
# no one on it each time the agent got another name, as a pod does.
SERVER = 'agent'
# What stands for a value Octavia left unset, which is not None.
UNSET = {'__unset__': True}

_client = None
_client_lock = threading.Lock()


def encode(value):
    """A request as what a message can carry."""
    if isinstance(value, o_datamodels.UnsetType):
        return dict(UNSET)
    if isinstance(value, dict):
        return {key: encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(item) for item in value]
    return value


def decode(value):
    if value == UNSET:
        return o_datamodels.Unset
    if isinstance(value, dict):
        return {key: decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode(item) for item in value]
    return value


def _get_client():
    global _client
    with _client_lock:
        if _client is None:
            # A message no queue takes is an error, not a load balancer
            # left pending with nobody to work on it.
            options = messaging.TransportOptions(at_least_once=True)
            _client = messaging.get_rpc_client(
                messaging.get_rpc_transport(cfg.CONF),
                messaging.Target(topic=TOPIC, version=VERSION),
                transport_options=options)
        return _client


def send(requests):
    """Have an agent do the requests of one call, in their order."""
    _get_client().cast({}, 'handle', requests=encode(requests))


class RequestEndpoint:
    target = messaging.Target(version=VERSION)

    def __init__(self, helper):
        self._helper = helper

    def handle(self, ctxt, requests):
        operation = []
        for request in decode(requests):
            if request['type'] == ovn_const.REQ_TYPE_MEMBER_BATCH_UPDATE:
                operation.extend(self._member_batch_update(request['info']))
            else:
                operation.append(request)
        if operation:
            self._helper.add_requests(operation)

    def _member_batch_update(self, info):
        pool_id = info[constants.POOL_ID]
        try:
            return self._helper.member_batch_requests(
                pool_id, info[constants.MEMBERS])
        except Exception:
            LOG.exception('Could not tell what to change of the members of '
                          'pool %s', pool_id)
            self._helper.fail_pool(pool_id)
            return []


def start_server(helper):
    """Take the requests of the API. The caller stops what it returns."""
    server = messaging.get_rpc_server(
        messaging.get_rpc_transport(cfg.CONF),
        messaging.Target(topic=TOPIC, server=SERVER),
        [RequestEndpoint(helper)], executor='threading')
    server.start()
    return server


def _left_behind(server):
    """The messages the server acknowledged and handed to nobody.

    A server that stops goes on being sent messages until its connection
    closes, and closing it reads and acknowledges what had come by then,
    after the thread that hands messages over has ended. They are kept in
    the listener of the driver, which has no other way to them.
    """
    listener = getattr(getattr(server, 'listener', None),
                       '_poll_style_listener', None)
    incoming = getattr(listener, 'incoming', None)
    left = []
    while isinstance(incoming, list) and incoming:
        left.append(incoming.pop(0))
    return left


def stop_server(server, helper):
    """Stop taking requests, and take those the stop would have lost."""
    server.stop()
    server.wait()
    endpoint = RequestEndpoint(helper)
    taken = 0
    for message in _left_behind(server):
        try:
            content = message.message
            if content.get('method') != 'handle':
                continue
            endpoint.handle(message.ctxt, **content['args'])
            taken += 1
        except Exception:
            LOG.exception('Could not take a request the message bus had '
                          'acknowledged while it stopped')
    if taken:
        LOG.warning('Took %d requests the message bus had acknowledged '
                    'while it stopped', taken)
