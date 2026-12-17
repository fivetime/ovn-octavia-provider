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

"""Reads and writes of single rows, by UUID, past the in-memory copy.

The copy only holds what the provider keeps needing. The rest belongs to
others, like the ports of the members, and is read here when it is needed.
The server finds a row by its UUID at once, but reads the whole table for any
other condition, on the one thread that serves everybody: so only by UUID.
"""

import errno
import os
import uuid

from oslo_log import log as logging
from oslo_utils import timeutils
from ovs import jsonrpc
from ovs import poller
from ovs import stream
from ovsdbapp.backend.ovs_idl import idlutils


LOG = logging.getLogger(__name__)

# Operations in a transaction: one of them holds up the server for long.
BATCH = 200


class DirectError(Exception):
    """The server did not do what it was asked."""


def _exchange(remote, request, watch, timeout):
    left = int((timeout - watch.elapsed()) * 1000)
    error, strm = stream.Stream.open_block(stream.Stream.open(remote),
                                           max(0, left))
    if error:
        raise DirectError(f'{remote}: {os.strerror(error)}')
    rpc = jsonrpc.Connection(strm)
    try:
        error = rpc.send(request)
        while not error:
            rpc.run()
            error, reply = rpc.recv()
            if error == errno.EAGAIN:
                left = int((timeout - watch.elapsed()) * 1000)
                if left <= 0:
                    raise DirectError(f'{remote}: no answer in time')
                error = 0
                block = poller.Poller()
                rpc.wait(block)
                rpc.recv_wait(block)
                block.timer_wait(left)
                block.block()
            elif not error and reply.id == request.id and reply.type in (
                    jsonrpc.Message.T_REPLY, jsonrpc.Message.T_ERROR):
                return reply
        raise DirectError(f'{remote}: {os.strerror(error)}')
    finally:
        rpc.close()


def transact(connection, schema, operations, timeout):
    """Run operations as one transaction, on the first server that answers.

    :returns: the result of each operation.
    :raises: DirectError, with nothing done unless the answer was lost.
    """
    last = None
    for remote in idlutils.parse_connection(connection):
        request = jsonrpc.Message.create_request(
            'transact', [schema] + operations)
        try:
            with timeutils.StopWatch() as watch:
                reply = _exchange(remote, request, watch, timeout)
        except DirectError as e:
            LOG.info('Could not read from the OVN database: %s', e)
            last = e
            continue
        if reply.error:
            raise DirectError(str(reply.error))
        for result in reply.result:
            if result and result.get('error'):
                raise DirectError(
                    f"{result['error']}: {result.get('details')}")
        return reply.result[:len(operations)]
    raise last or DirectError('no server to connect to')


def to_python(value):
    """A value of the protocol as sets, dicts and UUIDs."""
    if isinstance(value, list) and len(value) == 2:
        kind, content = value
        if kind == 'uuid':
            return uuid.UUID(content)
        if kind == 'set':
            return {to_python(item) for item in content}
        if kind == 'map':
            return {to_python(key): to_python(item) for key, item in content}
    return value


def where_uuid(row_uuid):
    return [['_uuid', '==', ['uuid', str(row_uuid)]]]


def as_set(value):
    """What an optional column or a set holds: one value comes bare."""
    return value if isinstance(value, set) else {value}


def read_rows(connection, schema, table, uuids, columns, timeout):
    """The rows of table with these uuids, as dicts; some may be gone."""
    uuids = list(uuids)
    rows = []
    for start in range(0, len(uuids), BATCH):
        results = transact(
            connection, schema,
            [{'op': 'select', 'table': table, 'where': where_uuid(row_uuid),
              'columns': ['_uuid'] + list(columns)}
             for row_uuid in uuids[start:start + BATCH]], timeout)
        for result in results:
            rows.extend({column: to_python(value)
                         for column, value in row.items()}
                        for row in result['rows'])
    return rows
