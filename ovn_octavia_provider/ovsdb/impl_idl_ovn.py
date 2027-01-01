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

import atexit
import contextlib
import uuid as uuidlib

import netaddr
from neutron_lib import constants as n_const
from neutron_lib import exceptions as n_exc
from oslo_log import log
from oslo_serialization import jsonutils
from oslo_utils import strutils
from ovsdbapp.backend import ovs_idl
from ovsdbapp.backend.ovs_idl import command
from ovsdbapp.backend.ovs_idl import connection
from ovsdbapp.backend.ovs_idl import idlutils
from ovsdbapp.backend.ovs_idl import rowview
from ovsdbapp.backend.ovs_idl import transaction as idl_trans
from ovsdbapp.schema.ovn_northbound import impl_idl as nb_impl_idl
from ovsdbapp.schema.ovn_southbound import impl_idl as sb_impl_idl
import tenacity

from ovn_octavia_provider.common import config
from ovn_octavia_provider.common import constants as ovn_const
from ovn_octavia_provider.common import exceptions as ovn_exc
from ovn_octavia_provider.common import utils
from ovn_octavia_provider.i18n import _
from ovn_octavia_provider.ovsdb import direct
from ovn_octavia_provider.ovsdb import ovsdb_monitor


LOG = log.getLogger(__name__)


class OvnNbTransaction(idl_trans.Transaction):

    def __init__(self, *args, **kwargs):
        # NOTE(lucasagomes): The bump_nb_cfg parameter is only used by
        # the agents health status check
        self.bump_nb_cfg = kwargs.pop('bump_nb_cfg', False)
        super().__init__(*args, **kwargs)

    def pre_commit(self, txn):
        if not self.bump_nb_cfg:
            return
        self.api.nb_global.increment('nb_cfg')


class Backend(ovs_idl.Backend):

    def is_table_present(self, table_name):
        return table_name in self._tables

    def is_col_present(self, table_name, col_name):
        return self.is_table_present(table_name) and (
            col_name in self._tables[table_name].columns)

    # Check for a column match in the table. If not found do a retry with
    # a stop delay of 10 secs. This function would be useful if the caller
    # wants to verify for the presence of a particular row in the table
    # with the column match before doing any transaction.
    # Eg. We can check if Logical_Switch row is present before adding a
    # logical switch port to it.
    @tenacity.retry(retry=tenacity.retry_if_exception_type(RuntimeError),
                    wait=tenacity.wait_exponential(),
                    stop=tenacity.stop_after_delay(10),
                    reraise=True)
    def check_for_row_by_value_and_retry(self, table, column, match):
        try:
            idlutils.row_by_value(self.idl, table, column, match)
        except idlutils.RowNotFound as e:
            msg = (_("%(match)s does not exist in %(column)s of %(table)s")
                   % {'match': match, 'column': column, 'table': table})
            raise RuntimeError(msg) from e


class OvsdbConnectionUnavailable(n_exc.ServiceUnavailable):
    message = _("OVS database connection to %(db_schema)s failed with error: "
                "'%(error)s'. Verify that the OVS and OVN services are "
                "available and that the 'ovn_nb_connection' and "
                "'ovn_sb_connection' configuration options are correct.")


class FindLbInTableCommand(command.ReadOnlyCommand):
    def __init__(self, api, lb, table):
        super().__init__(api)
        self.lb = lb
        self.table = table

    def run_idl(self, txn):
        self.result = [
            rowview.RowView(item) for item in
            self.api.tables[self.table].rows.values()
            if self.lb in item.load_balancer]


class LsHasHealthCheckSourceCommand(command.ReadOnlyCommand):
    """Whether a health check probes a port of the switch from source_ip.

    Addresses repeat across networks, so the switch is part of the question.
    It is answered from the ports of the switch and not from its load
    balancers: a switch taken off its router loses those, while their
    ip_port_mappings still name its ports.
    """

    def __init__(self, api, switch, source_ip):
        super().__init__(api)
        self.switch = switch
        if netaddr.IPAddress(source_ip).version == n_const.IP_VERSION_6:
            self.source_ip = f'[{source_ip}]'
        else:
            self.source_ip = source_ip

    def run_idl(self, txn):
        ports = self.api.ls_ports(self.switch, ['name'])
        lbs = self.api.tables['Load_Balancer'].rows
        index = lbs.indexes[IpPortMappingIndex.NAME]
        self.result = False
        for lsp in ports:
            value = f"{lsp['name']}:{self.source_ip}"
            for uuid in index.get(value):
                lb = lbs.get(uuid)
                if lb and lb.health_check:
                    self.result = True
                    return


class FindByIndexCommand(command.ReadOnlyCommand):
    """The rows an index has for a value, that meet the conditions."""

    def __init__(self, api, index, value, *conditions):
        super().__init__(api)
        self.index = index
        self.value = value
        self.conditions = conditions

    def run_idl(self, txn):
        rows = self.api.tables[self.index.TABLE].rows
        found = [rows[uuid]
                 for uuid in rows.indexes[self.index.NAME].get(self.value)]
        self.result = [rowview.RowView(row) for row in found
                       if idlutils.row_match(row, self.conditions)]


# NOTE(froyo): remove this class once ovsdbapp manages the IPv6 into [ ]
# https://bugs.launchpad.net/ovsdbapp/+bug/2057471
class DelBackendFromIPPortMapping(command.BaseCommand):
    table = 'Load_Balancer'

    def __init__(self, api, lb, backend_ip):
        super().__init__(api)
        self.lb = lb
        if netaddr.IPNetwork(backend_ip).version == n_const.IP_VERSION_6:
            self.backend_ip = f'[{backend_ip}]'
        else:
            self.backend_ip = backend_ip

    def run_idl(self, txn):
        try:
            ovn_lb = self.api.lookup(self.table, self.lb)
            ovn_lb.delkey('ip_port_mappings', self.backend_ip)
        except Exception:
            LOG.exception("Error deleting backend %s from ip_port_mappings "
                          "for LB uuid %s", str(self.backend_ip), str(self.lb))


# NOTE(froyo): remove this class once ovsdbapp manages the IPv6 into [ ]
# https://bugs.launchpad.net/ovsdbapp/+bug/2057471
class AddBackendToIPPortMapping(command.BaseCommand):
    table = 'Load_Balancer'

    def __init__(self, api, lb, backend_ip, port_name, src_ip):
        super().__init__(api)
        self.lb = lb
        self.backend_ip = backend_ip
        self.port_name = port_name
        self.src_ip = src_ip
        if netaddr.IPNetwork(backend_ip).version == n_const.IP_VERSION_6:
            self.backend_ip = f'[{backend_ip}]'
            self.src_ip = f'[{src_ip}]'

    def run_idl(self, txn):
        try:
            lb = self.api.lookup(self.table, self.lb)
            lb.setkey('ip_port_mappings', self.backend_ip,
                      '%s:%s' % (self.port_name, self.src_ip))
        except Exception:
            LOG.exception("Error adding backend %s to ip_port_mappings "
                          "for LB uuid %s", str(self.backend_ip), str(self.lb))


class LbUpdateMemberStatusCommand(command.BaseCommand):
    """Merge member statuses into a load balancer's neutron:member_status.

    The JSON under the key is rewritten from the row as it stands when the
    transaction is built, under verify(), so a status another writer
    stored since the caller read the row survives the retry instead of
    being overwritten. A status of None drops the member's entry.
    """
    table = 'Load_Balancer'

    def __init__(self, api, lb, statuses):
        super().__init__(api)
        self.lb = lb
        self.statuses = statuses

    def run_idl(self, txn):
        lb = self.api.lookup(self.table, self.lb)
        lb.verify('external_ids')
        external_ids = getattr(lb, 'external_ids', {})
        try:
            stored = jsonutils.loads(
                external_ids.get(ovn_const.OVN_MEMBER_STATUS_KEY))
        except (TypeError, ValueError):
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        for member_id, status in self.statuses.items():
            if status is None:
                stored.pop(member_id, None)
            else:
                stored[member_id] = status
        if stored:
            external_ids[ovn_const.OVN_MEMBER_STATUS_KEY] = jsonutils.dumps(
                stored)
        else:
            external_ids.pop(ovn_const.OVN_MEMBER_STATUS_KEY, None)
        setattr(lb, 'external_ids', external_ids)


class LbRefuseWithoutBackendsCommand(command.BaseCommand):
    """Give a load balancer made before it the option and the empty VIPs.

    The VIPs come from the row as it stands when the transaction is built,
    under verify(), so a request changing it meanwhile is not undone.
    """
    table = 'Load_Balancer'

    def __init__(self, api, lb, frame_vip_ips):
        super().__init__(api)
        self.lb = lb
        self.frame_vip_ips = frame_vip_ips

    def run_idl(self, txn):
        lb = self.api.lookup(self.table, self.lb)
        lb.verify('external_ids')
        lb.verify('vips')
        options = dict(getattr(lb, 'options', {}),
                       **ovn_const.LB_OPTIONS_REJECT)
        if options != lb.options:
            setattr(lb, 'options', options)
        vips = self.frame_vip_ips(lb, lb.external_ids)
        if vips != lb.vips:
            setattr(lb, 'vips', vips)


class OvsdbNbOvnIdl(nb_impl_idl.OvnNbApiIdlImpl, Backend):
    def __init__(self, connection):
        super().__init__(connection)
        self.idl._session.reconnect.set_probe_interval(
            config.get_ovn_ovsdb_probe_interval())

    @property
    def nb_global(self):
        return next(iter(self.tables['NB_Global'].rows.values()))

    def create_transaction(self, check_error=False, log_errors=True,
                           bump_nb_cfg=False):
        return OvnNbTransaction(
            self, self.ovsdb_connection, self.ovsdb_connection.timeout,
            check_error, log_errors, bump_nb_cfg=bump_nb_cfg)

    @contextlib.contextmanager
    def transaction(self, *args, **kwargs):
        """A wrapper on the ovsdbapp transaction to work with revisions.

        This method is just a wrapper around the ovsdbapp transaction
        to handle revision conflicts correctly.
        """
        try:
            with super().transaction(*args, **kwargs) as t:
                yield t
        except ovn_exc.RevisionConflict as e:
            LOG.info('Transaction aborted. Reason: %s', e)

    def find_lb_in_table(self, lb, table):
        return FindLbInTableCommand(self, lb, table)

    def lb_update_member_status(self, lb_uuid, statuses):
        return LbUpdateMemberStatusCommand(self, lb_uuid, statuses)

    def lb_refuse_without_backends(self, lb_uuid, frame_vip_ips):
        return LbRefuseWithoutBackendsCommand(self, lb_uuid, frame_vip_ips)

    def ls_has_health_check_source(self, switch, source_ip):
        return LsHasHealthCheckSourceCommand(self, switch, source_ip)

    def lb_find_by_pool_key(self, pool_key):
        return FindByIndexCommand(self, PoolKeyIndex, pool_key)

    def lb_find_by_health_monitor(self, hm_id):
        return FindByIndexCommand(self, LbHealthMonitorIndex, hm_id)

    def lb_find_by_ip_port_mapping(self, value, *conditions):
        return FindByIndexCommand(self, IpPortMappingIndex, value,
                                  *conditions)

    def lbhc_find_by_health_monitor(self, hm_id):
        return FindByIndexCommand(self, HealthCheckMonitorIndex, hm_id)

    def lrp_find_by_network(self, switch):
        return FindByIndexCommand(self, RouterPortNetworkIndex, switch)

    def ls_ports(self, switch, columns):
        """Columns of every port of a logical switch, as a list of dicts.

        Read from the server: the copy only has the ports of the VIPs.
        """
        ls = self.lookup('Logical_Switch', switch)
        return self._read_referenced('Logical_Switch', ls.uuid, 'ports',
                                     'Logical_Switch_Port', columns)

    def lr_nats(self, router, columns):
        """Columns of every NAT rule of a logical router, as dicts."""
        lr = self.lookup('Logical_Router', router)
        return self._read_referenced('Logical_Router', lr.uuid, 'nat',
                                     'NAT', columns)

    def _read_referenced(self, table, row_uuid, column, ref_table, columns):
        timeout = self.ovsdb_connection.timeout
        remote = self.ovsdb_connection.idl.conn_string
        uuids = set()
        for row in direct.read_rows(remote, OvnNbIdlForLb.SCHEMA, table,
                                    [row_uuid], [column], timeout):
            uuids |= direct.as_set(row[column])
        return direct.read_rows(remote, OvnNbIdlForLb.SCHEMA, ref_table,
                                uuids, columns, timeout)

    def nat_centralize(self, nat_uuid):
        """Have the gateway serve a floating IP, not the member's host."""
        direct.transact(
            self.ovsdb_connection.idl.conn_string, OvnNbIdlForLb.SCHEMA,
            [{'op': 'update', 'table': 'NAT',
              'where': direct.where_uuid(nat_uuid),
              'row': {'external_mac': ['set', []],
                      'logical_port': ['set', []]}}],
            self.ovsdb_connection.timeout)

    # NOTE(froyo): remove this method once ovsdbapp manages the IPv6 into [ ]
    def lb_del_ip_port_mapping(self, lb_uuid, backend_ip):
        return DelBackendFromIPPortMapping(self, lb_uuid, backend_ip)

    # NOTE(froyo): remove this method once ovsdbapp manages the IPv6 into [ ]
    def lb_add_ip_port_mapping(self, lb_uuid, backend_ip, port_name, src_ip):
        return AddBackendToIPPortMapping(self, lb_uuid, backend_ip, port_name,
                                         src_ip)


class OvsdbSbOvnIdl(sb_impl_idl.OvnSbApiIdlImpl, Backend):
    def __init__(self, connection):
        super().__init__(connection)
        self.idl._session.reconnect.set_probe_interval(
            config.get_ovn_ovsdb_probe_interval())

    def service_monitor_find_by_port(self, logical_port, *conditions):
        return FindByIndexCommand(self, ServiceMonitorPortIndex, logical_port,
                                  *conditions)

    def service_monitor_find_by_chassis(self, chassis_name, *conditions):
        return FindByIndexCommand(self, ServiceMonitorChassisIndex,
                                  chassis_name, *conditions)


class RowIndex:
    """Rows of a table by values found in them.

    What keeps a lookup from reading the whole table when ovsdbapp has no
    index for it: its own are of whole columns, not of what is in a map.

    The table of rows itself calls add(), remove() and clear(), as for the
    indexes of python-ovs, whenever a row goes in or out: a change takes the
    row out and puts it back. Following the notifications instead would miss
    some, as they come after the rows changed, stop at the first one that
    raises and say nothing of the rows dropped by a reconnection. An
    exception here would leave the table half updated, so values() must not
    raise whatever the row holds.
    """

    TABLE = None
    COLUMN = None
    # Not the name of the column, by which ovsdbapp finds the indexes it can
    # use for a condition.
    NAME = None

    # Read by python-ovs to update an index with the columns a transaction
    # sets. This one only has what the server sent.
    columns = ()

    def __init__(self):
        # {value: uuid}, or a set of them where several rows have the value:
        # nearly every value is of one row, and some are of thousands.
        self._uuids = {}

    @classmethod
    def install(cls, idl):
        idl.tables[cls.TABLE].rows.indexes[cls.NAME] = cls()

    @staticmethod
    def values(value):
        """The values to find a row by, from what COLUMN holds."""
        raise NotImplementedError()

    def _values(self, row):
        # The attribute of the row would give the value of our own
        # transaction in flight, which may never be committed. There is no
        # data yet in a row that such a transaction inserts.
        value = ovsdb_monitor.committed(row, self.COLUMN)
        return set() if value is None else set(self.values(value))

    def add(self, row):
        for value in self._values(row):
            held = self._uuids.setdefault(value, row.uuid)
            if isinstance(held, set):
                held.add(row.uuid)
            elif held != row.uuid:
                self._uuids[value] = {held, row.uuid}

    def remove(self, row):
        for value in self._values(row):
            held = self._uuids.get(value)
            if isinstance(held, set):
                held.discard(row.uuid)
            if not held or held == row.uuid:
                self._uuids.pop(value, None)

    def clear(self):
        self._uuids.clear()

    def get(self, value):
        held = self._uuids.get(value, ())
        return (held,) if isinstance(held, uuidlib.UUID) else tuple(held)


class IpPortMappingIndex(RowIndex):
    """Load balancers by the values of their ip_port_mappings.

    A value, '<member logical port>:<health check source>', names a port of
    one switch, so unlike an address it means the same thing everywhere.
    """
    TABLE = 'Load_Balancer'
    COLUMN = 'ip_port_mappings'
    NAME = 'ip_port_mapping_values'

    @staticmethod
    def values(mappings):
        return mappings.values()


class PoolKeyIndex(RowIndex):
    """Load balancers by the keys of the pools in their external_ids."""
    TABLE = 'Load_Balancer'
    COLUMN = 'external_ids'
    NAME = 'pool_keys'

    @staticmethod
    def values(external_ids):
        return [key for key in external_ids
                if key.startswith(ovn_const.LB_EXT_IDS_POOL_PREFIX)]


class LbHealthMonitorIndex(RowIndex):
    """Load balancers by the IDs of the health monitors they list."""
    TABLE = 'Load_Balancer'
    COLUMN = 'external_ids'
    NAME = 'lb_health_monitors'

    @staticmethod
    def values(external_ids):
        stored = external_ids.get(ovn_const.LB_EXT_IDS_HMS_KEY)
        if not stored:
            return []
        try:
            hm_ids = jsonutils.loads(stored)
        except ValueError:
            return []
        if not isinstance(hm_ids, list):
            return []
        return [hm_id for hm_id in hm_ids if isinstance(hm_id, str)]


class HealthCheckMonitorIndex(RowIndex):
    """Health checks by the ID of the health monitor they are for."""
    TABLE = 'Load_Balancer_Health_Check'
    COLUMN = 'external_ids'
    NAME = 'health_check_monitor'

    @staticmethod
    def values(external_ids):
        hm_id = external_ids.get(ovn_const.LB_EXT_IDS_HM_KEY)
        return [hm_id] if hm_id else []


class RouterPortNetworkIndex(RowIndex):
    """Router interfaces by the name of the switch of their network.

    Not the gateways: nobody asks for those, and an external network has one
    of every router.
    """
    TABLE = 'Logical_Router_Port'
    COLUMN = 'external_ids'
    NAME = 'router_port_network'

    @staticmethod
    def values(external_ids):
        network = external_ids.get(ovn_const.OVN_NETWORK_NAME_EXT_ID_KEY)
        gateway = strutils.bool_from_string(
            external_ids.get(ovn_const.OVN_ROUTER_IS_EXT_GW))
        return [utils.ovn_name(network)] if network and not gateway else []


class ServiceMonitorPortIndex(RowIndex):
    """Service monitors by the logical port they probe."""
    TABLE = 'Service_Monitor'
    COLUMN = 'logical_port'
    NAME = 'service_monitor_port'

    @staticmethod
    def values(name):
        # A list where the schema of the server has the column optional.
        return name if isinstance(name, list) else [name]


class ServiceMonitorChassisIndex(RowIndex):
    """Service monitors by the chassis that probes them."""
    TABLE = 'Service_Monitor'
    COLUMN = 'chassis_name'
    NAME = 'service_monitor_chassis'

    @staticmethod
    def values(name):
        # A list where the schema of the server has the column optional.
        return name if isinstance(name, list) else [name]


def _register(helper, tables):
    """Have the copy hold those columns of those tables the server has.

    What is not listed cannot be read from the copy: a column, or a
    reference to a row of a table, raises AttributeError.
    """
    schema = helper.schema_json['tables']
    for table, columns in tables.items():
        if table in schema:
            helper.register_columns(
                table, [column for column in columns
                        if column in schema[table]['columns']])


class OvnNbIdlForLb(ovsdb_monitor.OvnIdl):
    """What the provider keeps of the Northbound, one copy per process.

    In a large cloud nearly everything in there is the ports and NAT rules
    of others, and holding them is most of what starting takes.
    """
    SCHEMA = "OVN_Northbound"
    TABLES = {
        'Logical_Switch': ('name', 'external_ids', 'load_balancer'),
        'Logical_Switch_Port': ('name', 'external_ids'),
        'Load_Balancer': ('name', 'vips', 'protocol', 'external_ids',
                          'health_check', 'ip_port_mappings',
                          'selection_fields', 'options'),
        'Load_Balancer_Health_Check': ('vip', 'options', 'external_ids'),
        'Logical_Router': ('name', 'external_ids', 'load_balancer', 'ports',
                           'static_routes'),
        'Logical_Router_Port': ('name', 'networks', 'external_ids',
                                'gateway_chassis', 'ha_chassis_group'),
        'Logical_Router_Static_Route': ('ip_prefix',),
        # Only whether a router port has any.
        'Gateway_Chassis': ('name',),
        'HA_Chassis_Group': ('name',),
        'NB_Global': ('external_ids',),
    }
    VIP_PORTS = [['external_ids', 'includes', ['map', [
        [ovn_const.OVN_DEVICE_OWNER_EXT_ID_KEY, ovn_const.OVN_LB_VIP_PORT]]]]]

    def __init__(self, event_lock=None, notifier=True):
        relay = config.get_ovn_nb_relay_connection()
        self.conn_string = relay or config.get_ovn_nb_connection()
        ovsdb_monitor.check_and_set_ssl_files(self.SCHEMA)
        helper = self._get_ovsdb_helper(self.conn_string)
        _register(helper, self.TABLES)
        super().__init__(
            driver=None, remote=self.conn_string, schema=helper,
            notifier=notifier, event_lock=event_lock, leader_only=not relay)
        for index in (IpPortMappingIndex, PoolKeyIndex, LbHealthMonitorIndex,
                      HealthCheckMonitorIndex, RouterPortNetworkIndex):
            index.install(self)
        if self._vip_ports_marked():
            self.cond_change('Logical_Switch_Port', self.VIP_PORTS)

    def _vip_ports_marked(self):
        """Whether the VIP ports are known by their device_owner.

        Those made before 2026-04 get it from a maintenance task. Until it
        is done every port is taken, as leaving a VIP port out would lose
        the changes of its floating IP.
        """
        key = ovn_const.OVN_MAINTENANCE_KEY_PREFIX + 'vip-port-owner'
        try:
            results = direct.transact(
                self.conn_string, self.SCHEMA,
                [{'op': 'select', 'table': 'NB_Global', 'where': [],
                  'columns': ['external_ids']}],
                config.get_ovn_ovsdb_timeout())
            done = any(direct.to_python(row['external_ids']).get(key) ==
                       'done' for row in results[0]['rows'])
        except direct.DirectError as e:
            LOG.warning('Could not tell whether all the VIP ports have their '
                        'device owner: %s', e)
            done = False
        if not done:
            LOG.info('The VIP ports may not have their device owner yet, '
                     'keeping a copy of every port until the next start')
        return done

    @utils.retry()
    def _get_ovsdb_helper(self, connection_string):
        return idlutils.get_schema_helper(connection_string, self.SCHEMA)


class OvnNbIdlForEventLock(ovsdb_monitor.OvnIdl):
    """Holds the event lock on a connection of its own, with no data.

    python-ovs refuses to commit on a connection that waits for a lock, and
    the agent without it still writes. It is always to the leader of the
    cluster and never to a relay: each server has its own locks.
    """
    SCHEMA = OvnNbIdlForLb.SCHEMA

    def __init__(self, event_lock_name):
        self.conn_string = config.get_ovn_nb_connection()
        ovsdb_monitor.check_and_set_ssl_files(self.SCHEMA)
        helper = self._get_ovsdb_helper(self.conn_string)
        _register(helper, {'NB_Global': ('external_ids',)})
        super().__init__(driver=None, remote=self.conn_string, schema=helper,
                         notifier=False)
        self.event_lock_name = event_lock_name
        self.set_lock(event_lock_name)

    @utils.retry()
    def _get_ovsdb_helper(self, connection_string):
        return idlutils.get_schema_helper(connection_string, self.SCHEMA)

    def start(self):
        self.conn = connection.Connection(
            self, timeout=config.get_ovn_ovsdb_timeout())
        self.conn.start()

    def stop(self):
        self.conn.stop(timeout=config.get_ovn_ovsdb_timeout())


class OvnSbIdlForLb(ovsdb_monitor.OvnIdl):
    SCHEMA = "OVN_Southbound"
    TABLES = {
        'Service_Monitor': ('logical_port', 'ip', 'port', 'protocol',
                            'src_ip', 'status', 'chassis_name', 'remote'),
    }

    def __init__(self, event_lock_name=None, event_lock=None):
        relay = config.get_ovn_sb_relay_connection()
        self.conn_string = relay or config.get_ovn_sb_connection()
        ovsdb_monitor.check_and_set_ssl_files(self.SCHEMA)
        helper = self._get_ovsdb_helper(self.conn_string)
        _register(helper, self.TABLES)
        # Through relays the lock of this connection would be one for each
        # relay, so the events go by the lock that event_lock holds.
        super().__init__(
            driver=None, remote=self.conn_string, schema=helper,
            event_lock=event_lock if relay else None, leader_only=not relay)
        ServiceMonitorPortIndex.install(self)
        ServiceMonitorChassisIndex.install(self)
        self.event_lock_name = event_lock_name
        if self.event_lock_name and not relay:
            self.set_lock(self.event_lock_name)
        atexit.register(self.stop)

    @utils.retry()
    def _get_ovsdb_helper(self, connection_string):
        return idlutils.get_schema_helper(connection_string, self.SCHEMA)

    def start(self):
        self.conn = connection.Connection(
            self, timeout=config.get_ovn_ovsdb_timeout())
        return OvsdbSbOvnIdl(self.conn)

    def stop(self):
        # Close the running connection if it has been initalized
        if hasattr(self, 'conn'):
            if not self.conn.stop(timeout=config.get_ovn_ovsdb_timeout()):
                LOG.debug("Connection terminated to OvnSb "
                          "but a thread is still alive")
            del self.conn
        # complete the shutdown for the event handler
        self.notify_handler.shutdown()
        # Close the idl session
        self.close()
