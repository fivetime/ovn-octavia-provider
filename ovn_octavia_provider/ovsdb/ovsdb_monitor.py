# Copyright 2020 Red Hat, Inc.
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

import abc
import gc
import os
import threading

from oslo_config import cfg
from oslo_log import log
from ovs.db import idl as ovs_idl
from ovs.stream import Stream
from ovsdbapp.backend.ovs_idl import connection
from ovsdbapp.backend.ovs_idl import idlutils
from ovsdbapp import event

from ovn_octavia_provider.common import config as ovn_config

CONF = cfg.CONF
LOG = log.getLogger(__name__)


class _NoGarbageCollection:
    """Keeps the garbage collector off while any connection loads.

    It goes through all the rows again and again while they come, and finds
    nothing. It is one for the process, where each connection has a thread.

    What is there once the last one has loaded is then set aside, where the
    collector does not look: each of its full passes would otherwise go
    through the whole copy, with every thread of the process waiting.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._users = 0
        self._was_enabled = False
        self._set_aside = False

    def start(self):
        with self._lock:
            if not self._users:
                self._was_enabled = gc.isenabled()
                gc.disable()
            self._users += 1

    def stop(self):
        with self._lock:
            self._users -= 1
            if self._users:
                return
            if self._set_aside:
                # A copy that loads again leaves the rows it had: one full
                # pass, for what of them only the collector can free.
                gc.unfreeze()
                gc.collect()
            gc.freeze()
            self._set_aside = True
            if self._was_enabled:
                gc.enable()


NO_GC = _NoGarbageCollection()


def committed(row, column):
    """What the database holds in a column of a row.

    Not what our own transaction in flight would make of it, which may never
    be committed: None for a row that such a transaction inserts, as for a
    column that the server does not have. The value
    is the one the attribute of the row gives, with the UUID of a row in
    place of a reference to it.
    """
    if row._data is None or column not in row._table.columns:
        # The column is one the server does not have.
        return None
    if hasattr(type(row), 'committed'):
        # The python-ovs that keeps the rows as they came (lazy_rows) reads
        # this without making a Datum of the column.
        return row.committed(column)
    return row._data[column].to_python(lambda atom, base: atom)


class BaseOvnIdl(connection.OvsdbIdl):
    # For a python-ovs that knows of it, a column of a row becomes a Datum
    # when it is first read and not when it comes. Most are never read, and
    # making them all was most of what loading a large database took.
    lazy_rows = True

    @classmethod
    def from_server(cls, connection_string, schema_name):
        check_and_set_ssl_files(schema_name)
        helper = idlutils.get_schema_helper(connection_string, schema_name)
        helper.register_all()
        return cls(connection_string, helper)


class OvnIdl(BaseOvnIdl):

    def __init__(self, driver, remote, schema, notifier=True,
                 event_lock=None, leader_only=True):
        # Not only the leader for a relay: it is no member of the cluster,
        # and python-ovs never finds it fit otherwise.
        super().__init__(remote, schema, leader_only=leader_only)
        self.driver = driver
        if notifier:
            self.notify_handler = OvnDbNotifyHandler(driver)
        else:
            self.notify_handler = None
        # ovsdb lock name to acquire.
        # This event lock is used to handle the notify events sent by idl.Idl
        # idl.Idl will call notify function for the "update" rpc method it
        # receives from the ovsdb-server.
        # This event lock is required for the following reasons
        #  - If there are multiple neutron servers running, OvnWorkers of
        #    these neutron servers would receive the notify events from
        #    idl.Idl
        #
        #  - we do not want all the neutron servers to handle these events
        #
        #  - only the neutron server which has the lock will handle the
        #    notify events.
        #
        #  - In case the neutron server which owns this lock goes down,
        #    ovsdb server would assign the lock to one of the other neutron
        #    servers.
        self.event_lock_name = "ovn_provider_driver_event_lock"
        # The connection that holds the event lock, when it is not this one:
        # python-ovs commits nothing on a connection waiting for a lock.
        self._event_lock = event_lock
        # Whether the content of the database is still to come.
        self._loading = True
        self._no_gc = False
        # What the watched tables held before a reload, {name: {uuid: row}}.
        self._before_reload = None

    def cooperative_yield(self):
        # It sleeps on every row, which adds up to much of the load.
        if not self._loading:
            super().cooperative_yield()

    def run(self):
        if self._loading:
            self._stop_gc()
        try:
            changed = super().run()
            if self._loading and self.state == self.IDL_S_MONITORING:
                self._loading = False
                self._notify_lost()
            return changed
        finally:
            if self._no_gc:
                self._no_gc = False
                NO_GC.stop()

    def _stop_gc(self):
        if not self._no_gc:
            self._no_gc = True
            NO_GC.start()

    def _Idl__clear(self):
        """Keep the rows python-ovs drops to load the database again.

        It does so after a disconnection during which the server went past
        the few changes it remembers, then tells of every row as a new one
        and of none of those deleted meanwhile.
        """
        self._loading = True
        self._stop_gc()
        if self.notify_handler:
            before = self._before_reload or {}
            for name in self.notify_handler.watched_tables():
                if name in self.tables and len(self.tables[name].rows):
                    before.setdefault(name, {}).update(
                        self.tables[name].rows.items())
            self._before_reload = before or None
        super()._Idl__clear()

    def _notify_lost(self):
        """Tell of the rows that were gone when the database came back."""
        before, self._before_reload = self._before_reload, None
        for rows in (before or {}).values():
            for row in rows.values():
                self._dispatch(ovs_idl.ROW_DELETE, row, None)

    def notify(self, event, row, updates=None):
        if not self.notify_handler:
            return
        if self._before_reload and event == ovs_idl.ROW_CREATE:
            old = self._before_reload.get(row._table.name, {}).pop(
                row.uuid, None)
            if old is not None:
                changed = {column: old._data[column]
                           for column in row._table.columns
                           if committed(old, column) != committed(row, column)}
                if not changed:
                    return
                event = ovs_idl.ROW_UPDATE
                updates = ovs_idl.Row(self, row._table, row.uuid, changed)
        self._dispatch(event, row, updates)

    @property
    def holds_event_lock(self):
        """Whether this agent is the one that handles the events."""
        return (self._event_lock or self).has_lock

    def _dispatch(self, event, row, updates):
        # Do not handle the notification if the event lock is requested,
        # but not granted by the ovsdb-server.
        if (self._event_lock or self).is_lock_contended:
            return
        self.notify_handler.notify(event, row, updates)

    @abc.abstractmethod
    def post_connect(self):
        """Should be called after the idl has been initialized"""


class OvnDbNotifyHandler(event.RowEventHandler):
    ROW_CREATE = ovs_idl.ROW_CREATE

    def __init__(self, driver):
        super().__init__()
        self.driver = driver
        # What happened, kept until release(), or None to pass it on.
        self._held = None
        self._held_lock = threading.Lock()
        # The tables whose new rows are for some event.
        self._held_tables = frozenset()

    def watched_tables(self, kind=None):
        with self._lock:
            return frozenset(watched.table for watched in self._watched_events
                             if kind is None or kind in watched.events)

    def notify(self, event, row, updates=None):
        if self._keep_new(event, row):
            return
        # Matched first: a copy of a row costs more than all the rest of
        # loading it, and nearly none is for an event.
        matching = self.matching_events(event, row, updates)
        if not matching:
            return
        row = idlutils.frozen_row(row)
        with self._held_lock:
            if self._held is not None:
                self._held.append((matching, event, row, updates))
                return
        self._put(matching, event, row, updates)

    def _keep_new(self, event, row):
        """Keep a new row as it is, when the events are being kept.

        A match writes the whole row as text, so even that is left for the
        few that settled() does not leave out.
        """
        if event != self.ROW_CREATE or self._held is None:
            return False
        with self._held_lock:
            if self._held is None:
                return False
            if row._table.name in self._held_tables:
                self._held.append((None, event, row, None))
            return True

    def _put(self, matching, event, row, updates):
        for match in matching:
            self.notifications.put((match, event, row, updates))

    def hold(self):
        """Keep the events watched until what handles them is ready."""
        self._held_tables = self.watched_tables(self.ROW_CREATE)
        with self._held_lock:
            self._held = []

    def release(self, settled):
        """Pass on the events kept, and those to come.

        :param settled: called with each new row kept, tells those with
            nothing to do.
        """
        while True:
            with self._held_lock:
                held, self._held = self._held, []
                if not held:
                    self._held = None
                    return
            # Not under the lock, where the connection would wait.
            for matching, kind, row, updates in held:
                if matching is None:
                    try:
                        if settled(row):
                            continue
                        matching = self.matching_events(kind, row, updates)
                        if matching:
                            row = idlutils.frozen_row(row)
                    except Exception:
                        LOG.exception('Could not read a new row of %s',
                                      row._table.name)
                        continue
                self._put(matching, kind, row, updates)


def check_and_set_ssl_files(schema_name):
    if schema_name in ['OVN_Northbound', 'OVN_Southbound']:
        if schema_name == 'OVN_Northbound':
            priv_key_file = ovn_config.get_ovn_nb_private_key()
            cert_file = ovn_config.get_ovn_nb_certificate()
            ca_cert_file = ovn_config.get_ovn_nb_ca_cert()
        else:
            priv_key_file = ovn_config.get_ovn_sb_private_key()
            cert_file = ovn_config.get_ovn_sb_certificate()
            ca_cert_file = ovn_config.get_ovn_sb_ca_cert()

        if priv_key_file:
            if not os.path.exists(priv_key_file):
                LOG.error(f"Cannot find private key file for {schema_name}")
            else:
                Stream.ssl_set_private_key_file(priv_key_file)

        if cert_file:
            if not os.path.exists(cert_file):
                LOG.error(f"Cannot find private cert file for {schema_name}")
            else:
                Stream.ssl_set_certificate_file(cert_file)

        if ca_cert_file:
            if not os.path.exists(ca_cert_file):
                LOG.error(f"Cannot find ca cert file for {schema_name}")
            else:
                Stream.ssl_set_ca_cert_file(ca_cert_file)
    else:
        LOG.error(f"{schema_name} not supported")
