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

import inspect
import threading

from futurist import periodics
import netaddr
from neutron_lib import constants as n_const
import openstack
from oslo_config import cfg
from oslo_log import log as logging

from ovn_octavia_provider.common import clients
from ovn_octavia_provider.common import config as ovn_conf
from ovn_octavia_provider.common import constants as ovn_const
from ovn_octavia_provider.common import utils

CONF = cfg.CONF  # Gets Octavia Conf as it runs under o-api domain

LOG = logging.getLogger(__name__)


class MaintenanceThread(object):

    def __init__(self):
        self._callables = []
        self._thread = None
        self._worker = None

    def add_periodics(self, obj):
        for name, member in inspect.getmembers(obj):
            if periodics.is_periodic(member):
                LOG.info('Periodic task found: %(owner)s.%(member)s',
                         {'owner': obj.__class__.__name__, 'member': name})
                self._callables.append((member, (), {}))

    def start(self):
        if self._thread is None:
            self._worker = periodics.PeriodicWorker(self._callables)
            self._thread = threading.Thread(target=self._worker.start)
            self._thread.daemon = True
            self._thread.start()

    def stop(self):
        self._worker.stop()
        self._worker.wait()
        self._thread.join()
        self._worker = self._thread = None


class DBInconsistenciesPeriodics(object):

    def __init__(self, ovn_nbdb_api, frame_vip_ips=None):
        self.ovn_nbdb_api = ovn_nbdb_api
        self._frame_vip_ips = frame_vip_ips
        # The VIP ports that users made, which are not to be changed.
        self._user_vip_ports = set()

    def _done(self, task):
        """Whether a one-off task has finished, on any agent, ever.

        Each reads every port of its kind, or one per load balancer, on
        every start of every agent; once is enough.
        """
        for row in self.ovn_nbdb_api.db_list_rows('NB_Global').execute(
                check_error=True):
            if row.external_ids.get(ovn_const.OVN_MAINTENANCE_KEY_PREFIX +
                                    task) == 'done':
                return True
        return False

    def _mark_done(self, task):
        for row in self.ovn_nbdb_api.db_list_rows('NB_Global').execute(
                check_error=True):
            self.ovn_nbdb_api.db_set(
                'NB_Global', row.uuid,
                ('external_ids',
                 {ovn_const.OVN_MAINTENANCE_KEY_PREFIX + task: 'done'})
            ).execute(check_error=True)

    @periodics.periodic(spacing=600, run_immediately=True)
    def change_device_owner_lb_hm_ports(self):
        """Change the device_owner for the OVN LB HM port existing.

        The OVN LB HM port used for send the health checks to the backend
        members has a new device_owner, it will use the value
        onv-lb-hm:distributed in order to keep the behaviour on Neutron as a
        LOCALPORT. Also this change will add device-id as ovn-lb-hm:{subnet}
        to get more robust.
        """
        LOG.debug('Maintenance task: checking device_owner for OVN LB HM '
                  'ports.')
        if self._done('hm-port-owner'):
            raise periodics.NeverAgain()
        neutron_client = clients.get_neutron_client()
        ovn_lb_hm_ports = neutron_client.ports(
            device_owner=n_const.DEVICE_OWNER_DISTRIBUTED)

        check_neutron_support_new_device_owner = True
        for port in ovn_lb_hm_ports:
            if port.name.startswith('ovn-lb-hm'):
                LOG.debug('Maintenance task: updating device_owner and '
                          'adding device_id for port id %s', port.id)
                neutron_client.update_port(
                    port.id, device_owner=ovn_const.OVN_LB_HM_PORT_DISTRIBUTED,
                    device_id=port.name)

                # NOTE(froyo): Check that the port is now of type LOCALPORT in
                # the OVN NB DB or perform a rollback in other cases. Such
                # cases could indicate that Neutron is in the process of being
                # updated or that the user has forgotten to update Neutron to a
                # version that supports this change
                if check_neutron_support_new_device_owner:
                    port_types = [
                        lsp['type'] for lsp in self.ovn_nbdb_api.ls_ports(
                            utils.ovn_name(port.network_id), ['name', 'type'])
                        if lsp['name'] == port.id]
                    if port_types and port_types[0] != 'localport':
                        LOG.debug('Maintenance task: port %s updated but '
                                  'looks like Neutron does not support this '
                                  'new device_owner, or maybe is updating '
                                  'version, so restoring to old values and '
                                  'waiting another iteration of this task',
                                  port.id)
                        neutron_client.update_port(
                            port.id,
                            device_owner=n_const.DEVICE_OWNER_DISTRIBUTED,
                            device_id='')
                        # Break the loop as do not make sense change the rest
                        break
                    check_neutron_support_new_device_owner = False
        else:
            # NOTE(froyo): No ports found to update, or all of them done.
            LOG.debug('Maintenance task: no more ports left, stopping the '
                      'periodic task.')
            self._mark_done('hm-port-owner')
            raise periodics.NeverAgain()
        LOG.debug('Maintenance task: device_owner and device_id checked for '
                  'OVN LB HM ports.')

    @periodics.periodic(spacing=600, run_immediately=True)
    def add_device_owner_lb_vip_ports(self):
        """Backfill device_owner and device_id on legacy OVN LB VIP ports.

        Until LP#2150682 was fixed, the OVN Octavia provider
        created VIP and additional-VIP ports with empty ``device_owner``
        and empty ``device_id``. With those fields empty, Nova accepts an
        ``attach-interface`` request that targets the VIP port, which can
        leave OVN NAT state for an attached floating IP inconsistent
        (e.g. stale ``external_mac``) and break external connectivity to
        the load balancer.

        This task walks every OVN load balancer row and, for each VIP
        and additional-VIP port referenced from its ``external_ids``,
        sets ``device_id='lb-<lb_id>'`` and
        ``device_owner=ovn-lb:vip`` so existing deployments are aligned
        with the protection now applied at creation time.

        Since LP#2160551 was fixed, users can pass a
        pre-existing port via ``--vip-port-id``. Those ports are owned
        by the user and must not be modified by this task. Port
        provenance is determined by checking the port name prefix
        (``ovn-lb-vip-``): only provider-created ports are backfilled.

        Ports whose ``device_id`` is already set to a different value
        are intentionally skipped: rewriting them could mask a misuse
        the operator still needs to investigate.
        """
        LOG.debug('Maintenance task: checking device_owner and device_id '
                  'for OVN LB VIP ports.')
        if self._done('vip-port-owner'):
            raise periodics.NeverAgain()
        for ovn_lb in self.ovn_nbdb_api.db_list_rows(
                'Load_Balancer').execute(check_error=True):
            for port_id in self._vip_port_ids(ovn_lb):
                self._add_device_owner(ovn_lb.name, port_id)

        LOG.debug('Maintenance task: device_owner and device_id checked '
                  'for OVN LB VIP ports.')
        self._mark_done('vip-port-owner')
        raise periodics.NeverAgain()

    @periodics.periodic(spacing=600, run_immediately=True)
    def refuse_vips_without_backends(self):
        """Have the load balancers made before it refuse as the new ones do.

        A VIP without backends was left out of OVN, which then dropped
        what came to it; it is kept now, and OVN told to refuse.
        """
        if self._frame_vip_ips is None or self._done(
                'refuse-without-backends'):
            raise periodics.NeverAgain()
        for ovn_lb in self.ovn_nbdb_api.db_list_rows(
                'Load_Balancer').execute(check_error=True):
            # Neutron and other providers have load balancers here too.
            if not ovn_lb.name or (ovn_const.LB_EXT_IDS_VIP_KEY not in
                                   ovn_lb.external_ids):
                continue
            try:
                self.ovn_nbdb_api.lb_refuse_without_backends(
                    ovn_lb.uuid, self._frame_vip_ips).execute(
                        check_error=True)
            except Exception:
                LOG.exception('Maintenance task: could not have load '
                              'balancer %s refuse without backends; its '
                              'next change does', ovn_lb.name)
        self._mark_done('refuse-without-backends')
        raise periodics.NeverAgain()

    @periodics.periodic(spacing=3600)
    def check_vip_ports(self):
        """Give their device_owner back to the VIP ports without it.

        The copy of the Northbound has the ports with the device_owner of a
        VIP, so the changes of the floating IP of one without it are missed.
        """
        # NOTE: a port too new to be there has its device_owner in Neutron.
        known = {row.name for row in self.ovn_nbdb_api.db_list_rows(
            'Logical_Switch_Port').execute(check_error=True)}
        for ovn_lb in self.ovn_nbdb_api.db_list_rows(
                'Load_Balancer').execute(check_error=True):
            for port_id in self._vip_port_ids(ovn_lb):
                if port_id not in known and (
                        port_id not in self._user_vip_ports):
                    self._add_device_owner(ovn_lb.name, port_id)

    @staticmethod
    def _vip_port_ids(ovn_lb):
        if not ovn_lb.name:
            return []
        port_ids = ovn_lb.external_ids.get(
            ovn_const.LB_EXT_IDS_ADDIT_VIP_PORT_ID_KEY, '').split(',')
        port_ids.insert(0, ovn_lb.external_ids.get(
            ovn_const.LB_EXT_IDS_VIP_PORT_ID_KEY))
        return [port_id for port_id in port_ids if port_id]

    def _add_device_owner(self, lb_id, port_id):
        neutron_client = clients.get_neutron_client()
        expected_device_id = f'lb-{lb_id}'
        expected_device_owner = ovn_const.OVN_LB_VIP_PORT
        try:
            port = neutron_client.get_port(port_id)
        except openstack.exceptions.ResourceNotFound:
            LOG.debug('Maintenance task: VIP port %s no longer '
                      'exists, skipping', port_id)
            return

        if (port.device_owner == expected_device_owner and
                port.device_id == expected_device_id):
            return

        if not port.name.startswith(ovn_const.LB_VIP_PORT_PREFIX):
            LOG.debug('Maintenance task: VIP port %(port)s for LB '
                      '%(lb)s is user-provided (name=%(name)s), '
                      'not backfilling',
                      {'port': port.id, 'lb': lb_id, 'name': port.name})
            self._user_vip_ports.add(port_id)
            return

        if port.device_id and port.device_id != expected_device_id:
            # Something else already claimed this port (e.g. a
            # Nova instance through the very misuse this fix
            # prevents). Do not silently overwrite it; leave it
            # for the operator to inspect.
            LOG.warning('Maintenance task: VIP port %(port)s for LB '
                        '%(lb)s has unexpected device_id %(did)s, not '
                        'backfilling',
                        {'port': port.id, 'lb': lb_id,
                         'did': port.device_id})
            return

        LOG.debug('Maintenance task: setting device_owner=%s and '
                  'device_id=%s on VIP port %s',
                  expected_device_owner, expected_device_id, port.id)
        neutron_client.update_port(
            port.id,
            device_owner=expected_device_owner,
            device_id=expected_device_id)

    # TODO(froyo): Remove this in the Caracal+4 cycle
    @periodics.periodic(spacing=600, run_immediately=True)
    def format_ip_port_mappings_ipv6(self):
        """Give correct format to `ip_port_mappings` for IPv6 backend members.

        The `ip_port_mappings` field for OVN LBs should be a dictionary with
        keys following the format:
        `${MEMBER_IP}=${LSP_NAME_MEMBER}:${HEALTH_SRC_IP}`. However, when
        `MEMBER_IP` and `HEALTH_SRC_IP` are IPv6 addresses, they should be
        enclosed in `[]`.
        """
        LOG.debug('Maintenance task: Ensure correct formatting of '
                  'ip_port_mappings for IPv6 backend members.')
        ovn_lbs = self.ovn_nbdb_api.db_find_rows(
            'Load_Balancer', ('ip_port_mappings', '!=', {})).execute()
        for lb in ovn_lbs:
            mappings = {}
            for k, v in lb.ip_port_mappings.items():
                try:
                    # If first element is IPv4 (mixing IPv4 and IPv6 not
                    # allowed) or get AddrFormatError (IPv6 already fixed) we
                    # can jump to next item
                    if netaddr.IPNetwork(k).version == n_const.IP_VERSION_4:
                        break
                except netaddr.AddrFormatError:
                    break
                port_uuid, src_ip = v.split(':', 1)
                mappings[f'[{k}]'] = f'{port_uuid}:[{src_ip}]'
            if mappings:
                self.ovn_nbdb_api.db_clear(
                    'Load_Balancer', lb.uuid, 'ip_port_mappings'
                ).execute(check_error=True)
                self.ovn_nbdb_api.db_set(
                    'Load_Balancer', lb.uuid, ('ip_port_mappings', mappings)
                ).execute(check_error=True)

        LOG.debug('Maintenance task: no more ip_port_mappings to format, '
                  'stopping the periodic task.')
        raise periodics.NeverAgain()


class DeadChassisPeriodics(object):
    """Set offline the health checks a dead chassis can no longer probe.

    Neutron finds an ovn-controller dead only when its agents are listed,
    which is also what makes the chassis report in, so the listing is
    done here rather than waited for.
    """

    def __init__(self, helper, sb_idl, sb_api):
        self._helper = helper
        self._sb_idl = sb_idl
        self._sb_api = sb_api
        interval = ovn_conf.get_dead_chassis_check_interval()
        if interval:
            # A bound method takes no attributes, which periodic() sets.
            def offline_dead_chassis_monitors():
                self._offline_dead_chassis_monitors()
            self.offline_dead_chassis_monitors = periodics.periodic(
                spacing=interval)(offline_dead_chassis_monitors)

    def _offline_dead_chassis_monitors(self):
        # Only the agent holding the event lock acts, as for the events.
        if not self._sb_idl.holds_event_lock:
            return
        try:
            agents = list(clients.get_neutron_client().agents(
                binary=ovn_const.OVN_CONTROLLER_BINARY))
        except Exception:
            LOG.warning('Could not list the ovn-controller agents, leaving '
                        'the health checks as they are', exc_info=True)
            return
        dead = {(agent.configuration or {}).get('chassis_name') or agent.id
                for agent in agents if not agent.is_alive}
        try:
            self._helper.offline_dead_chassis_monitors(
                self._sb_api, dead, len(agents))
        except Exception:
            LOG.exception('Could not set offline the health checks of the '
                          'dead chassis %s', ', '.join(sorted(dead)))
