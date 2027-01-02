#    Copyright 2023 Red Hat, Inc. All rights reserved.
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

import collections
import threading
import time

from oslo_log import log as logging


LOG = logging.getLogger(__name__)


class OrderedWorkers:
    """Threads running requests, those with the same key one by one.

    Requests of a key run in the order they were submitted; requests of
    different keys run side by side, each key getting its turn after the
    others that wait. One submitted without a key could touch anything: it
    runs alone, after everything submitted before it and before everything
    submitted after it.
    """

    def __init__(self, handle, count, name='ovn-provider-request'):
        self._handle = handle
        self._changed = threading.Condition()
        # What waits for each key. A key stays in while its request runs,
        # and is in _ready when its next one may be started.
        self._waiting = {}
        self._ready = collections.deque()
        self._running = 0
        # A request without a key that waits for those before it, and
        # everything submitted since.
        self._held = collections.deque()
        self._closed = False
        self.threads = [
            threading.Thread(target=self._run, name=f'{name}-{number}',
                             daemon=True)
            for number in range(count)]

    def start(self):
        for thread in self.threads:
            thread.start()

    def submit(self, key, request):
        with self._changed:
            if self._closed:
                LOG.warning('Request %s came after the shutdown and is '
                            'dropped', request)
                return
            if key is None or self._held:
                self._held.append((key, request))
            else:
                self._enqueue(key, request)
            self._changed.notify()

    def has(self, key):
        """Whether a request of the key waits or runs, or may be held."""
        with self._changed:
            return key in self._waiting or bool(self._held)

    def take(self, key, wanted):
        """The requests that wait first for the key, while they are wanted.

        For the request of the key that runs, to do them along with itself.
        """
        taken = []
        with self._changed:
            waiting = self._waiting.get(key)
            while waiting and wanted(waiting[0]):
                taken.append(waiting.popleft())
        return taken

    def close(self):
        """Accept nothing more; the threads end once all is done."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()

    def join(self, timeout):
        """Wait for the threads to end after close(); whether all did."""
        end = time.monotonic() + timeout
        for thread in self.threads:
            thread.join(max(0, end - time.monotonic()))
        return not any(thread.is_alive() for thread in self.threads)

    def _enqueue(self, key, request):
        waiting = self._waiting.get(key)
        if waiting is None:
            self._waiting[key] = collections.deque([request])
            self._ready.append(key)
        else:
            waiting.append(request)

    def _next(self):
        """The next (key, request) to run, or None at the end."""
        with self._changed:
            while True:
                if self._ready:
                    key = self._ready.popleft()
                    self._running += 1
                    return key, self._waiting[key].popleft()
                if self._held and not self._running:
                    # Nothing before it is left: _held starts with a
                    # request without a key.
                    self._running += 1
                    return self._held.popleft()
                if self._closed and not self._running:
                    return None
                self._changed.wait()

    def _done(self, key):
        with self._changed:
            self._running -= 1
            if key is None:
                while self._held and self._held[0][0] is not None:
                    self._enqueue(*self._held.popleft())
            elif self._waiting[key]:
                self._ready.append(key)
            else:
                del self._waiting[key]
            self._changed.notify_all()

    def _run(self):
        while True:
            task = self._next()
            if task is None:
                return
            key, request = task
            try:
                self._handle(request)
            except Exception:
                # Whatever happens to a request, the thread goes on.
                LOG.exception('Unexpected exception in a request')
            finally:
                self._done(key)
