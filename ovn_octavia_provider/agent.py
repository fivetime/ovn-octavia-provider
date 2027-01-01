#    Copyright 2020 Red Hat, Inc. All rights reserved.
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

from concurrent import futures
import os

from oslo_log import log as logging

from ovn_octavia_provider.common import config as ovn_conf
from ovn_octavia_provider import event as ovn_event
from ovn_octavia_provider import helper as ovn_helper
from ovn_octavia_provider import lost_requests
from ovn_octavia_provider import maintenance
from ovn_octavia_provider.ovsdb import impl_idl_ovn
from ovn_octavia_provider import rpc


LOG = logging.getLogger(__name__)

OVN_EVENT_LOCK_NAME = "neutron_ovn_octavia_event_lock"


def _take_requests(helper):
    """Take what the API sends when it keeps no copy of OVN itself."""
    try:
        return rpc.start_server(helper)
    except Exception:
        # An API that does send would have nobody to send to and says so.
        LOG.exception('Cannot take the requests of the API from the '
                      'message bus')
        return None


def _set_ready(ready):
    """Say in the ready file, if one is set, whether requests are taken."""
    path = ovn_conf.get_agent_ready_file()
    if not path:
        return
    try:
        if ready:
            with open(path, 'w') as ready_file:
                ready_file.write(str(os.getpid()))
        elif os.path.exists(path):
            os.remove(path)
    except OSError:
        LOG.exception('Cannot update the ready file %s', path)


def OvnProviderAgent(exit_event):

    # NOTE (froyo): Move inside class in order to avoid
    # the issues on test scope colliding with Neutron
    # already registered options when this register was
    # called from outside of the class a soon this module
    # was imported, also to cover requirement from
    # OvnProviderHelper and intra references modules
    ovn_conf.register_opts()
    # One left by an agent that was killed would call this one ready.
    _set_ready(False)

    # One connection holds the lock for the events of the Northbound, and
    # another the only copy of it: the requests, the events and the
    # maintenance all read from that one.
    event_lock = impl_idl_ovn.OvnNbIdlForEventLock(OVN_EVENT_LOCK_NAME)
    event_lock.start()
    helper = ovn_helper.OvnProviderHelper(event_lock=event_lock, start=False)
    nb_handler = helper.nb_idl.notify_handler

    sb_events = [ovn_event.ServiceMonitorUpdateEvent(helper)]
    sb_idl = impl_idl_ovn.OvnSbIdlForLb(event_lock_name=OVN_EVENT_LOCK_NAME,
                                        event_lock=event_lock)
    sb_idl.notify_handler.watch_events(sb_events)
    sb_idl.notify_handler.hold()

    member_status = ovn_event.LoadBalancerMemberStatusEvent(helper,
                                                            sb_api=None)
    events = [ovn_event.LogicalRouterPortEvent(helper),
              ovn_event.LogicalSwitchPortUpdateEvent(helper),
              ovn_event.LoadBalancerVipFipEvent(helper),
              member_status]
    nb_handler.watch_events(events)
    nb_handler.hold()

    # Together, as much of it is waiting for the servers. The events of each
    # database read the other one, so they are kept until both have come.
    with futures.ThreadPoolExecutor(max_workers=1) as executor:
        sb_loaded = executor.submit(sb_idl.start)
        helper.start()
        sb_api = member_status.sb_api = sb_loaded.result()
    sb_idl.notify_handler.release(helper.settled)
    nb_handler.release(helper.settled)

    # NOTE(froyo): Maintenance task initialization added here
    # as it will be a long life task managed through the Octavia
    # driver agent -- unlike the OVNProviderDriver which is a
    # short life service invocated by Octavia API.
    maintenance_thread = maintenance.MaintenanceThread()
    maintenance_thread.add_periodics(
        maintenance.DBInconsistenciesPeriodics(
            helper.ovn_nbdb_api, frame_vip_ips=helper._frame_vip_ips))
    maintenance_thread.add_periodics(
        maintenance.DeadChassisPeriodics(
            helper, sb_idl, sb_api))
    maintenance_thread.add_periodics(
        lost_requests.LostRequests(helper,
                                   lambda: sb_idl.holds_event_lock))
    maintenance_thread.start()

    # Only now that OVN is loaded: until then another agent takes them, or
    # they wait in the queue.
    request_server = _take_requests(helper)
    _set_ready(bool(request_server))

    LOG.info('OVN provider agent has started.')
    exit_event.wait()
    LOG.info('OVN provider agent is exiting.')
    _set_ready(False)
    if request_server:
        rpc.stop_server(request_server, helper)
    # What was taken is done before OVN is let go of: nobody else has it,
    # and Octavia would wait for it until it is given up as lost.
    if not helper.finish_requests(ovn_conf.get_agent_stop_timeout()):
        LOG.warning('OVN provider agent leaves requests it had taken and '
                    'not finished.')
    nb_handler.unwatch_events(events)
    event_lock.stop()
    sb_idl.notify_handler.unwatch_events(sb_events)
    sb_idl.stop()
    maintenance_thread.stop()
