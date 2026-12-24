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

import time

from futurist import periodics
from octavia_lib.common import constants
from oslo_log import log as logging

from ovn_octavia_provider.common import clients
from ovn_octavia_provider.common import config as ovn_conf
from ovn_octavia_provider.common import constants as ovn_const
from ovn_octavia_provider import driver as ovn_driver

LOG = logging.getLogger(__name__)

PENDING = (constants.PENDING_CREATE, constants.PENDING_UPDATE,
           constants.PENDING_DELETE)
# What the status tree of Octavia calls each kind, and a status report.
KINDS = {'listeners': constants.LISTENERS,
         'pools': constants.POOLS,
         'members': constants.MEMBERS,
         'health_monitor': constants.HEALTHMONITORS}


class LostRequests:
    """Do what load balancers wait for and no agent has a request for.

    A message of the API is lost with the broker that held it, and what it
    asked for is still what Octavia has: the load balancer is made in OVN
    as Octavia has it, and what was being deleted is deleted.
    """

    def __init__(self, helper, has_lock):
        self._helper = helper
        self._has_lock = has_lock
        self._driver = ovn_driver.OvnProviderDriver(helper=helper)
        self._timeout = ovn_conf.get_lost_request_timeout()
        # The state each waiting load balancer was seen in, and since when.
        self._waiting = {}
        helper.handle_requests(ovn_const.REQ_TYPE_LB_REDO, self.redo)
        if self._timeout and ovn_conf.get_requests_through_agent():
            # A bound method takes no attributes, which periodic() sets.
            def redo_lost_requests():
                self.look()
            self.redo_lost_requests = periodics.periodic(
                spacing=min(self._timeout, 60))(redo_lost_requests)

    def _pending(self):
        client = clients.get_octavia_client()
        return {lb.id: (status, lb.updated_at)
                for status in PENDING
                for lb in client.load_balancers(
                    provider=ovn_const.PROVIDER_NAME,
                    provisioning_status=status)}

    def look(self):
        # Only the agent holding the event lock acts, as for the events.
        if not self._has_lock():
            self._waiting = {}
            return
        try:
            pending = self._pending()
        except Exception:
            LOG.warning('Could not list the load balancers that wait for '
                        'a change', exc_info=True)
            return
        now = time.monotonic()
        waiting = {}
        for lb_id, state in pending.items():
            known = self._waiting.get(lb_id)
            since = known[1] if known and known[0] == state else now
            if (now - since >= self._timeout and
                    not self._helper.has_requests_of(lb_id)):
                LOG.warning('Load balancer %s has been %s for %d seconds '
                            'with no request for it here: doing it from '
                            'what Octavia has', lb_id, state[0], now - since)
                self._helper.add_request({
                    'type': ovn_const.REQ_TYPE_LB_REDO,
                    'info': {constants.ID: lb_id}})
                # Tried again after as long, should this not end it.
                since = now
            waiting[lb_id] = (state, since)
        self._waiting = waiting

    def _statuses(self, lb_id):
        """The status tree of the load balancer, None if it is gone."""
        response = clients.get_octavia_client().get(
            f'/lbaas/loadbalancers/{lb_id}/status')
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()['statuses']['loadbalancer']

    def _children(self, tree, pool_id=None, found=None):
        """{(kind, id): (provisioning status, pool id)} of all it has."""
        found = {} if found is None else found
        for key, kind in KINDS.items():
            children = tree.get(key) or []
            if isinstance(children, dict):
                children = [children]
            for child in children:
                found[kind, child[constants.ID]] = (
                    child.get(constants.PROVISIONING_STATUS), pool_id)
                self._children(
                    child, child[constants.ID] if key == 'pools' else None,
                    found)
        return found

    def redo(self, info):
        lb_id = info[constants.ID]
        # It may have ended while this waited for its turn.
        tree = self._statuses(lb_id)
        if not tree or tree[constants.PROVISIONING_STATUS] not in PENDING:
            return None
        if tree[constants.PROVISIONING_STATUS] == constants.PENDING_DELETE:
            # All it has goes with it, or it has nothing.
            return self._helper.lb_delete({constants.ID: lb_id,
                                           'cascade': True})
        loadbalancer = self._driver.provider_loadbalancer(lb_id)
        made = self._driver._ensure_loadbalancer(loadbalancer)
        # Not made, its VIP port gone for one: an error, and not done again.
        outcome = constants.ERROR if self._failed(made) else constants.ACTIVE
        children = self._children(tree)
        status = {constants.LOADBALANCERS: [
            {constants.ID: lb_id,
             constants.PROVISIONING_STATUS: outcome}]}
        for (kind, child_id), (provisioning, _pool) in children.items():
            if provisioning in (constants.PENDING_CREATE,
                                constants.PENDING_UPDATE):
                status.setdefault(kind, []).append(
                    {constants.ID: child_id,
                     constants.PROVISIONING_STATUS: outcome})
        if outcome == constants.ACTIVE:
            self._delete(loadbalancer, children)
        return status

    @staticmethod
    def _failed(made):
        if not isinstance(made, dict):
            return False
        return any(
            lb.get(constants.PROVISIONING_STATUS) == constants.ERROR
            for lb in made.get(constants.LOADBALANCERS) or ())

    def _delete(self, loadbalancer, children):
        """Ask again for the deletions, which run after this request."""
        def deleted(kind, child_id):
            return children.get((kind, child_id), (None,))[0] == (
                constants.PENDING_DELETE)

        def ask(delete, what):
            try:
                delete(what)
            except Exception:
                LOG.exception('Could not ask again for the deletion of %s',
                              what)

        for pool in loadbalancer.pools or ():
            if deleted(constants.POOLS, pool.pool_id):
                # With its members and its health monitor.
                continue
            if pool.healthmonitor and deleted(
                    constants.HEALTHMONITORS,
                    pool.healthmonitor.healthmonitor_id):
                ask(self._driver.health_monitor_delete, pool.healthmonitor)
            for member in pool.members or ():
                if deleted(constants.MEMBERS, member.member_id):
                    ask(self._driver.member_delete, member)
        for listener in loadbalancer.listeners or ():
            if deleted(constants.LISTENERS, listener.listener_id):
                ask(self._driver.listener_delete, listener)
        for pool in loadbalancer.pools or ():
            if deleted(constants.POOLS, pool.pool_id):
                ask(self._driver.pool_delete, pool)
