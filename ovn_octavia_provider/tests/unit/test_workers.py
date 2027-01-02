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
import random
import threading
import time

from oslotest import base

from ovn_octavia_provider import workers


TIMEOUT = 10


class TestOrderedWorkers(base.BaseTestCase):

    def _workers(self, handle, count=4):
        pool = workers.OrderedWorkers(handle, count)
        pool.start()
        self.addCleanup(self._finish, pool)
        return pool

    def _finish(self, pool):
        pool.close()
        for thread in pool.threads:
            thread.join(TIMEOUT)
            self.assertFalse(thread.is_alive())

    def test_has_what_waits_or_runs_and_what_may_be_held(self):
        release, started = threading.Event(), threading.Event()

        def handle(request):
            started.set()
            release.wait(TIMEOUT)

        pool = self._workers(handle, count=2)
        self.addCleanup(release.set)
        self.assertFalse(pool.has('a'))
        pool.submit('a', 'runs')
        self.assertTrue(started.wait(TIMEOUT))
        self.assertTrue(pool.has('a'))
        self.assertFalse(pool.has('b'))
        # One without a key may be about any.
        pool.submit(None, 'alone')
        self.assertTrue(pool.has('b'))
        release.set()
        self._finish(pool)
        self.assertFalse(pool.has('a'))
        self.assertFalse(pool.has('b'))

    def test_what_runs_takes_what_waits_behind_it_while_wanted(self):
        done, taken, end = [], [], threading.Event()

        def handle(request):
            if request == 'first':
                # Those of the key that wait are there by now.
                submitted.wait(TIMEOUT)
                taken.extend(pool.take('a', lambda req: req.startswith('e')))
            done.append(request)
            if request == 'last':
                end.set()

        submitted = threading.Event()
        pool = self._workers(handle, count=2)
        for request in ('first', 'e1', 'e2', 'other', 'e3', 'last'):
            pool.submit('a', request)
        submitted.set()
        self.assertTrue(end.wait(TIMEOUT))
        self.assertEqual(['e1', 'e2'], taken)
        # Nothing overtakes what was not wanted.
        self.assertEqual(['first', 'other', 'e3', 'last'], done)

    def test_taking_all_that_waits_leaves_the_key_done(self):
        started, submitted = threading.Event(), threading.Event()
        taken = []

        def handle(request):
            started.set()
            submitted.wait(TIMEOUT)
            taken.extend(pool.take('a', lambda req: True))

        pool = self._workers(handle, count=1)
        pool.submit('a', 'first')
        self.assertTrue(started.wait(TIMEOUT))
        pool.submit('a', 'second')
        submitted.set()
        self._finish(pool)
        self.assertEqual(['second'], taken)
        self.assertFalse(pool.has('a'))
        self.assertEqual([], pool.take('a', lambda req: True))

    def test_a_stuck_key_holds_up_only_itself(self):
        release, others, done = threading.Event(), threading.Event(), []

        def handle(request):
            if request == 'stuck':
                release.wait(TIMEOUT)
            done.append(request)
            if request == 'last':
                others.set()

        pool = self._workers(handle, count=2)
        self.addCleanup(release.set)
        pool.submit('a', 'stuck')
        pool.submit('a', 'behind')
        for request in ('b', 'c', 'last'):
            pool.submit(request, request)
        self.assertTrue(others.wait(TIMEOUT))
        self.assertEqual(['b', 'c', 'last'], done)
        release.set()
        self._finish(pool)
        self.assertEqual(['stuck', 'behind'], done[3:])

    def test_without_a_key_runs_alone_and_in_its_turn(self):
        running, seen = set(), []
        lock = threading.Lock()

        def handle(request):
            with lock:
                running.add(request)
                seen.append((request, frozenset(running)))
            time.sleep(0.01)
            with lock:
                running.discard(request)

        pool = self._workers(handle)
        for request in ('a1', 'b1', 'a2'):
            pool.submit(request[0], request)
        pool.submit(None, 'alone')
        for request in ('a3', 'c1'):
            pool.submit(request[0], request)
        pool.submit(None, 'alone too')
        pool.submit('a', 'a4')
        self._finish(pool)
        names = [request for request, _ in seen]
        self.assertEqual({'a1', 'b1', 'a2'}, set(names[:3]))
        self.assertEqual('alone', names[3])
        self.assertEqual({'a3', 'c1'}, set(names[4:6]))
        self.assertEqual(['alone too', 'a4'], names[6:])
        for request, beside in seen:
            if request.startswith('alone'):
                self.assertEqual({request}, beside)

    def test_a_key_takes_turns_with_the_others(self):
        done, start = [], threading.Event()

        def handle(request):
            start.wait(TIMEOUT)
            done.append(request)

        pool = self._workers(handle, count=1)
        for request in ('a1', 'a2', 'a3', 'b1'):
            pool.submit(request[0], request)
        start.set()
        self._finish(pool)
        self.assertEqual(['a1', 'b1', 'a2', 'a3'],
                         sorted(done[:2]) + done[2:])
        self.assertLess(done.index('b1'), done.index('a3'))

    def test_a_failure_is_not_the_end(self):
        done = []

        def handle(request):
            if request == 'bad':
                raise ValueError()
            done.append(request)

        pool = self._workers(handle, count=1)
        for key in ('a', None):
            pool.submit(key, 'bad')
            pool.submit(key, 'good')
        self._finish(pool)
        self.assertEqual(['good', 'good'], done)

    def test_nothing_is_taken_after_the_end(self):
        done = []
        pool = self._workers(done.append)
        pool.submit('a', 1)
        pool.close()
        pool.submit('a', 2)
        self._finish(pool)
        self.assertEqual([1], done)

    def test_join_waits_for_what_was_taken(self):
        release = threading.Event()
        done = []

        def handle(request):
            release.wait(TIMEOUT)
            done.append(request)

        pool = self._workers(handle, count=2)
        for request in range(6):
            pool.submit(request % 3, request)
        pool.close()
        self.assertFalse(pool.join(0.2))
        release.set()
        self.assertTrue(pool.join(TIMEOUT))
        self.assertEqual(list(range(6)), sorted(done))

    def test_many_at_random(self):
        rand = random.Random(1)
        lock = threading.Lock()
        running, order = set(), collections.defaultdict(list)
        finished, errors, most = set(), [], []

        def handle(request):
            key, number, before = request
            with lock:
                if key in running or None in running or (
                        key is None and running):
                    errors.append(('beside', request, set(running)))
                if key is None and not before <= finished:
                    errors.append(('early', request))
                running.add(key)
                most.append(len(running))
                order[key].append(number)
            if rand.random() < 0.2:
                time.sleep(0.001)
            with lock:
                running.discard(key)
                finished.add(number)

        pool = self._workers(handle, count=6)
        expected = collections.defaultdict(list)
        for number in range(3000):
            key = None if rand.random() < 0.01 else rand.randrange(20)
            expected[key].append(number)
            pool.submit(key, (key, number, (
                frozenset(range(number)) if key is None else None)))
        self._finish(pool)
        self.assertEqual([], errors)
        self.assertEqual(expected, order)
        self.assertGreater(max(most), 1)
        # Nothing is kept for a key that is done.
        self.assertEqual({}, pool._waiting)
