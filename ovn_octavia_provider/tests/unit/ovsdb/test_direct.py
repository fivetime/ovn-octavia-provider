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
import json
import socket
import threading
import uuid

from neutron.tests import base  # noqa: N530

from ovn_octavia_provider.ovsdb import direct


class _Server:
    """A server of the OVSDB protocol that gives one answer, or none."""

    def __init__(self, result=None, error=None, chunks=1, silent=False):
        self.requests = []
        self._answer = {'result': result, 'error': error}
        self._chunks = chunks
        self._silent = silent
        self._socket = socket.create_server(('127.0.0.1', 0))
        self.remote = 'tcp:127.0.0.1:%d' % self._socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        connection, _address = self._socket.accept()
        data = b''
        while True:
            data += connection.recv(65536)
            try:
                request = json.loads(data)
                break
            except ValueError:
                if not data:
                    return
        self.requests.append(request)
        if self._silent:
            connection.recv(1)
            return
        # An inactivity probe comes whenever the server likes.
        connection.sendall(json.dumps(
            {'method': 'echo', 'params': [], 'id': 'echo'}).encode())
        reply = json.dumps(dict(self._answer, id=request['id'])).encode()
        size = len(reply) // self._chunks + 1
        for start in range(0, len(reply), size):
            connection.sendall(reply[start:start + size])
        connection.close()

    def close(self):
        self._socket.close()


class TestTransact(base.BaseTestCase):

    def _server(self, **kwargs):
        server = _Server(**kwargs)
        self.addCleanup(server.close)
        return server

    def _closed(self):
        server = socket.create_server(('127.0.0.1', 0))
        port = server.getsockname()[1]
        server.close()
        return f'tcp:127.0.0.1:{port}'

    def test_answer_larger_than_a_read(self):
        result = [{'rows': [{'name': 'x' * 200000}]}]
        server = self._server(result=result, chunks=5)
        operation = {'op': 'select'}
        self.assertEqual(result, direct.transact(
            server.remote, 'DB', [operation], 5))
        self.assertEqual(['DB', operation], server.requests[0]['params'])

    def test_next_server(self):
        server = self._server(result=[{}])
        self.assertEqual([{}], direct.transact(
            f'{self._closed()},{server.remote}', 'DB', [{}], 5))

    def test_no_server(self):
        self.assertRaises(direct.DirectError, direct.transact,
                          f'{self._closed()},{self._closed()}', 'DB', [{}], 5)

    def test_no_answer(self):
        server = self._server(silent=True)
        error = self.assertRaises(direct.DirectError, direct.transact,
                                  server.remote, 'DB', [{}], 0.2)
        self.assertIn('no answer in time', str(error))

    def test_refused(self):
        # An operation that fails is told of in its place, and one that
        # fails at the commit after the last.
        for answer in ({'error': 'unknown database'},
                       {'result': [{'error': 'timed out'}, None]},
                       {'result': [{}, {'error': 'referential integrity'}]}):
            server = self._server(**answer)
            self.assertRaises(direct.DirectError, direct.transact,
                              server.remote, 'DB', [{}], 5)


class TestToPython(base.BaseTestCase):

    def test_values(self):
        row = uuid.uuid4()
        for value, expected in (
                ('a', 'a'), (1, 1), (True, True),
                (['uuid', str(row)], row),
                (['set', []], set()),
                (['set', [['uuid', str(row)]]], {row}),
                (['map', [['a', 'b'], ['c', 'd']]], {'a': 'b', 'c': 'd'})):
            self.assertEqual(expected, direct.to_python(value))

    def test_as_set(self):
        self.assertEqual({'a'}, direct.as_set('a'))
        self.assertEqual({'a', 'b'}, direct.as_set({'a', 'b'}))
        self.assertEqual(set(), direct.as_set(set()))
