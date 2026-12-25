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

from keystoneauth1 import loading as ks_loading
from oslo_config import cfg
from oslo_config import types
from oslo_log import log as logging

from ovn_octavia_provider.i18n import _

LOG = logging.getLogger(__name__)


ovn_opts = [
    cfg.ListOpt('ovn_nb_connection',
                default=['tcp:127.0.0.1:6641'],
                item_type=types.String(regex=r'^(tcp|ssl|unix):.+'),
                help=_('The connection string for the OVN_Northbound OVSDB.\n'
                       'Use tcp:IP:PORT for TCP connection.\n'
                       'Use ssl:IP:PORT for SSL connection. The '
                       'ovn_nb_private_key, ovn_nb_certificate and '
                       'ovn_nb_ca_cert are mandatory.\n'
                       'Use unix:FILE for unix domain socket connection.')),
    cfg.ListOpt('ovn_nb_relay_connection',
                default=[],
                item_type=types.String(regex=r'^(tcp|ssl|unix):.+'),
                help=_('The connection string for OVSDB relays of the '
                       'OVN_Northbound, in the form of ovn_nb_connection '
                       'and with the same SSL files. When set, the provider '
                       'reads the database and writes to it through them, '
                       'which keeps the first download of the database off '
                       'the servers of the cluster. Locks are still taken '
                       'on ovn_nb_connection: a lock is known to the one '
                       'server it was asked of.')),
    cfg.StrOpt('ovn_nb_private_key',
               default='',
               help=_('The PEM file with private key for SSL connection to '
                      'OVN-NB-DB')),
    cfg.StrOpt('ovn_nb_certificate',
               default='',
               help=_('The PEM file with certificate that certifies the '
                      'private key specified in ovn_nb_private_key')),
    cfg.StrOpt('ovn_nb_ca_cert',
               default='',
               help=_('The PEM file with CA certificate that OVN should use to'
                      ' verify certificates presented to it by SSL peers')),
    cfg.ListOpt('ovn_sb_connection',
                default=['tcp:127.0.0.1:6642'],
                item_type=types.String(regex=r'^(tcp|ssl|unix):.+'),
                help=_('The connection string for the OVN_Southbound OVSDB.\n'
                       'Use tcp:IP:PORT for TCP connection.\n'
                       'Use ssl:IP:PORT for SSL connection. The '
                       'ovn_sb_private_key, ovn_sb_certificate and '
                       'ovn_sb_ca_cert are mandatory.\n'
                       'Use unix:FILE for unix domain socket connection.')),
    cfg.ListOpt('ovn_sb_relay_connection',
                default=[],
                item_type=types.String(regex=r'^(tcp|ssl|unix):.+'),
                help=_('The connection string for OVSDB relays of the '
                       'OVN_Southbound, in the form of ovn_sb_connection '
                       'and with the same SSL files. When set, the provider '
                       'reads the database through them and takes no lock '
                       'there: a lock is known to the one server it was '
                       'asked of.')),
    cfg.StrOpt('ovn_sb_private_key',
               default='',
               help=_('The PEM file with private key for SSL connection to '
                      'OVN-SB-DB')),
    cfg.StrOpt('ovn_sb_certificate',
               default='',
               help=_('The PEM file with certificate that certifies the '
                      'private key specified in ovn_sb_private_key')),
    cfg.StrOpt('ovn_sb_ca_cert',
               default='',
               help=_('The PEM file with CA certificate that OVN should use to'
                      ' verify certificates presented to it by SSL peers')),
    cfg.IntOpt('ovsdb_connection_timeout',
               default=180,
               help=_('Timeout in seconds for the OVSDB '
                      'connection transaction')),
    cfg.IntOpt('ovsdb_retry_max_interval',
               default=180,
               help=_('Max interval in seconds between '
                      'each retry to get the OVN NB and SB IDLs')),
    cfg.IntOpt('ovsdb_probe_interval',
               min=0,
               default=60000,
               help=_('The probe interval in for the OVSDB session in '
                      'milliseconds. If this is zero, it disables the '
                      'connection keepalive feature. If non-zero the value '
                      'will be forced to at least 1000 milliseconds. Defaults '
                      'to 60 seconds.')),
    cfg.IntOpt('dead_chassis_check_interval',
               min=0,
               default=40,
               help=_('How often, in seconds, Neutron is asked which '
                      'ovn-controller agents are alive. The health checks '
                      'of members on a chassis found dead are set offline, '
                      'as its ovn-controller, the only one probing them, '
                      'can no longer do it. Asking is what makes Neutron '
                      'check, at most every half agent_down_time, so this '
                      'should be a little longer than that. Zero disables '
                      'the check.')),
    cfg.FloatOpt('dead_chassis_max_ratio',
                 min=0.0,
                 max=1.0,
                 default=0.5,
                 help=_('Above this share of the chassis found dead at once, '
                        'nothing is set offline: that many failing together '
                        'is taken for a fault of the control plane rather '
                        'than of the chassis.')),
    cfg.IntOpt('request_workers',
               min=1,
               default=4,
               help=_('How many load balancers each process works on at '
                      'once. Requests of one load balancer always run one '
                      'by one, in the order they came. With one worker a '
                      'request that has to wait, for Neutron or for its '
                      'status to be accepted, holds up every other load '
                      'balancer of the process.')),
    cfg.BoolOpt('requests_through_agent',
                default=False,
                help=_('Have the API send what it is asked to the driver '
                       'agents over the message bus, and keep no copy of '
                       'the OVN Northbound itself. Every driver agent has '
                       'to run a version that takes those messages before '
                       'this is set.')),
    cfg.IntOpt('lost_request_timeout',
               default=300,
               min=0,
               help=_('With requests_through_agent, the seconds a load '
                      'balancer may wait for a change no agent has a '
                      'request for, before the agent holding the event lock '
                      'does it from what Octavia has: the message was lost. '
                      '0 leaves such a load balancer waiting.')),
    cfg.IntOpt('agent_stop_timeout',
               default=45,
               min=0,
               help=_('The seconds an agent that stops goes on with the '
                      'requests it has taken before it leaves the rest, '
                      'which wait for lost_request_timeout. Keep it under '
                      '[driver_agent] provider_agent_shutdown_timeout, '
                      'after which the agent is killed.')),
    cfg.StrOpt('agent_ready_file',
               help=_('A file the agent writes its process ID to once it '
                      'takes the requests of the API, and removes when it '
                      'stops. A readiness probe can tell from it when a new '
                      'agent may replace an old one. Unset writes none.')),
]

neutron_opts = [
    cfg.StrOpt('endpoint', help=_('A new endpoint to override the endpoint '
                                  'in the keystone catalog.'),
               deprecated_for_removal=True,
               deprecated_reason=_('The endpoint_override option defined by '
                                   'keystoneauth1 is the new name for this '
                                   'option.'),
               deprecated_since='Antelope'),
    cfg.StrOpt('endpoint_type', help=_('Endpoint interface in identity '
                                       'service to use'),
               deprecated_for_removal=True,
               deprecated_reason=_('This option was replaced by the '
                                   'valid_interfaces option defined by '
                                   'keystoneauth.'),
               deprecated_since='Antelope'),
    cfg.StrOpt('ca_certificates_file',
               help=_('CA certificates file path'),
               deprecated_for_removal=True,
               deprecated_reason=_('The cafile option defined by '
                                   'keystoneauth1 is the new name for this '
                                   'option.'),
               deprecated_since='Antelope'),
]


def handle_neutron_deprecations(conf=None):
    # Apply neutron deprecated options to their new setting if needed
    if conf is None:
        conf = cfg.CONF

    # Basicaly: if the value of the deprecated option is not the default:
    # * convert it to a valid "new" value if needed
    # * set it as the default for the new option
    # Thus [neutron].<new_option> has an higher precedence than
    # [neutron].<deprecated_option>
    loc = conf.get_location('endpoint', 'neutron')
    if loc and loc.location != cfg.Locations.opt_default:
        conf.set_default('endpoint_override', conf.neutron.endpoint,
                         'neutron')

    loc = conf.get_location('endpoint_type', 'neutron')
    if loc and loc.location != cfg.Locations.opt_default:
        endpoint_type = conf.neutron.endpoint_type.replace('URL', '')
        conf.set_default('valid_interfaces', [endpoint_type],
                         'neutron')

    loc = conf.get_location('ca_certificates_file', 'neutron')
    if loc and loc.location != cfg.Locations.opt_default:
        conf.set_default('cafile', conf.neutron.ca_certificates_file,
                         'neutron')


def register_plugin_opts(conf):
    """Register ovn-octavia-provider options on the given ConfigOpts."""
    not_found_msg = 'Not found any opts under group ovn registered by Neutron'
    _register_opts(ovn_opts, 'ovn', conf, not_found_msg)

    _register_opts(neutron_opts, 'neutron', conf)

    ks_loading.register_auth_conf_options(conf, 'service_auth')
    _register_opts(ks_loading.session.get_conf_options(), 'service_auth', conf)
    _register_opts(
        ks_loading.adapter.get_conf_options(include_deprecated=False),
        'service_auth', conf, replace=('-', '_')
    )

    ks_loading.register_auth_conf_options(conf, 'neutron')
    _register_opts(ks_loading.session.get_conf_options(), 'neutron', conf)
    _register_opts(
        ks_loading.adapter.get_conf_options(include_deprecated=False),
        'neutron', conf, replace=('-', '_')
    )

    auth_type = conf.service_auth.auth_type
    conf.set_default('auth_type', auth_type, 'neutron')

    handle_neutron_deprecations(conf)


def register_opts():
    register_plugin_opts(cfg.CONF)


def _register_opts(opts, group, conf=None, not_found_msg=None,
                   replace=('', '')):
    if conf is None:
        conf = cfg.CONF
    # NOTE (ricolin): To prevent DuplicateOptError
    missing_opts = opts
    try:
        registered_opts = [opt for opt in getattr(conf, group)]
        missing_opts = [
            opt for opt in opts if (
                opt.name not in registered_opts and
                opt.name.replace(replace[0], replace[1]) not in registered_opts
            )
        ]
    except cfg.NoSuchOptError:
        msg = not_found_msg if not_found_msg else (
            f"Not found any opts under group {group}")
        LOG.info(msg)
    conf.register_opts(missing_opts, group=group)


def list_opts():
    return [
        ('ovn', ovn_opts),
        ('neutron', neutron_opts),
    ]


def get_ovn_nb_connection():
    return ','.join(cfg.CONF.ovn.ovn_nb_connection)


def get_ovn_nb_relay_connection():
    return ','.join(cfg.CONF.ovn.ovn_nb_relay_connection)


def get_ovn_nb_private_key():
    return cfg.CONF.ovn.ovn_nb_private_key


def get_ovn_nb_certificate():
    return cfg.CONF.ovn.ovn_nb_certificate


def get_ovn_nb_ca_cert():
    return cfg.CONF.ovn.ovn_nb_ca_cert


def get_ovn_sb_connection():
    return ','.join(cfg.CONF.ovn.ovn_sb_connection)


def get_ovn_sb_relay_connection():
    return ','.join(cfg.CONF.ovn.ovn_sb_relay_connection)


def get_ovn_sb_private_key():
    return cfg.CONF.ovn.ovn_sb_private_key


def get_ovn_sb_certificate():
    return cfg.CONF.ovn.ovn_sb_certificate


def get_ovn_sb_ca_cert():
    return cfg.CONF.ovn.ovn_sb_ca_cert


def get_ovn_ovsdb_timeout():
    return cfg.CONF.ovn.ovsdb_connection_timeout


def get_ovn_ovsdb_retry_max_interval():
    return cfg.CONF.ovn.ovsdb_retry_max_interval


def get_ovn_ovsdb_probe_interval():
    return cfg.CONF.ovn.ovsdb_probe_interval


def get_request_workers():
    return cfg.CONF.ovn.request_workers


def get_requests_through_agent():
    return cfg.CONF.ovn.requests_through_agent


def get_lost_request_timeout():
    return cfg.CONF.ovn.lost_request_timeout


def get_agent_stop_timeout():
    return cfg.CONF.ovn.agent_stop_timeout


def get_agent_ready_file():
    return cfg.CONF.ovn.agent_ready_file


def get_dead_chassis_check_interval():
    return cfg.CONF.ovn.dead_chassis_check_interval


def get_dead_chassis_max_ratio():
    return cfg.CONF.ovn.dead_chassis_max_ratio
