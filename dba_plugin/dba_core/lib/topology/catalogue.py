# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""What a topology project file may name: kinds, package sources,
components, target vendors and the server options the engine owns.

The contract (dba_plugin/docs/topology-manager-contract.md, sections 3.2 to
3.4) lists the same; this module is where the code reads it from. Settings
are described as fields (:func:`settings_fields.field`), as the vendor
objects' settings are, so validation checks them by their description and a
form can be built from the same description.
"""

# cSpell:ignore mysqlsh MariaDB garbd wsrep nginx maxscale

from dba_plugin.dba_core.lib import debian, settings_fields as sf
from dba_plugin.dba_core.lib.packages import layout
from dba_plugin.dba_core.lib.settings_fields import field

# --- Database sets -------------------------------------------------------------

KIND_ASYNC = "async"
KIND_GALERA = "galera"
# The kinds format version 1 accepts; raft is reserved for a later version.
KINDS = (KIND_ASYNC, KIND_GALERA)
# How to settle an async set where several members take writes: deploy
# refuses it, and the status names it.
SETTLE_SEVERAL_WRITERS = "Make all but one read-only (SET GLOBAL read_only = ON), then deploy again."
RESERVED_KINDS = ("raft",)

PACKAGES_COMMUNITY = "community"
PACKAGES_ENTERPRISE = "enterprise"
# Where a set's server packages come from, and whether that needs the
# commercial download key.
PACKAGE_SOURCES = {
    PACKAGES_COMMUNITY: {"key": False},
    PACKAGES_ENTERPRISE: {"key": True},
}

TLS_MODES = ("off", "on", "required")

# --- Components ----------------------------------------------------------------

MARIADB = "mariadb"
GARBD = "garbd"
MAXSCALE = "maxscale"
REST_DAEMON = "rest_daemon"
NGINX = "nginx"
AGENT = "agent"
MONITORING = "monitoring"
WORKBENCH = "workbench"

# The components a node group may host. Each has
#
# * ``settings`` - the fields design.components.<component> takes;
# * ``key`` - whether it needs the commercial download key;
# * ``member`` - whether hosting it makes a node a member of its group's
#   database set, in which case the group names that set;
# * ``set_kinds`` - the kinds of set it can be a member of, where not all;
# * ``needs`` - components one of which the topology must host as well,
#   with what they are needed for;
# * ``single`` - whether it runs on one node of one group only;
# * ``with`` - the component whose group it must share.
# What the agent collects without a `collectors` setting, all it can.
COLLECTOR_NODE = "node"
COLLECTOR_MARIADB = "mariadb"
COLLECTORS = (COLLECTOR_NODE, COLLECTOR_MARIADB)

# A user of the Workbench: Keycloak takes no name under 3 characters.
_WORKBENCH_USER = r"[a-z][a-z0-9_-]{2,31}"

COMPONENTS = {
    MARIADB: {"member": True},
    GARBD: {"member": True, "set_kinds": (KIND_GALERA,)},
    MAXSCALE: {
        "key": True,
        "settings": {
            "listeners": field("Listeners", "The ports MaxScale listens on, with their routers.",
                               sf.OBJECT_LIST),
        },
    },
    REST_DAEMON: {
        "needs": ((MARIADB, MAXSCALE), "a `mariadb` or `maxscale` to connect to"),
        "settings": {
            "metadata_schema": field("Metadata schema", "The schema the REST Daemons share.", min_length=1),
        },
    },
    NGINX: {
        "needs": ((REST_DAEMON,), "a `rest_daemon` to balance across"),
        "settings": {
            "certificate": field("Certificate", "Where nginx's public certificate comes from.",
                                 choices=["self_signed", "acme", "provided"], strict=True),
        },
    },
    AGENT: {
        "needs": ((MONITORING,), "a `monitoring` to send its data to"),
        "settings": {
            "collectors": field("Collectors", "The collectors the agent runs: `node` for the host's figures, "
                                "`mariadb` for the server's; both without it.", sf.LIST, min_length=1,
                                choices=list(COLLECTORS), strict=True),
            "interval": field("Interval", "How often the agent collects, in seconds; 15 without it.", sf.INTEGER,
                              minimum=1, maximum=3600),
        },
    },
    MONITORING: {
        "single": True,
        "settings": {
            "retention_days": field("Retention", "How many days of metrics to keep; 15 without it.", sf.INTEGER,
                                    minimum=1),
        },
    },
    WORKBENCH: {
        "with": MONITORING,
        "settings": {
            "users": field("Users", "Who may sign in to the Workbench, by user name. Each gets a first password and "
                           "sets up an authenticator app at the first sign-in. Needed where it is deployed.",
                           sf.LIST, min_length=1, pattern=_WORKBENCH_USER),
            "managers": field("Managers", "Those of its `users` who may manage the deployment from the Workbench; "
                              "nobody without it.", sf.LIST, min_length=1, pattern=_WORKBENCH_USER),
        },
    },
}

# The components that make a node a member of its group's database set.
SET_MEMBERS = tuple(name for name, component in COMPONENTS.items() if component.get("member"))

# --- What this version can deploy ----------------------------------------------

# The kinds and components a deployment can be built with today. Each phase
# adds what it delivers; validation warns about the others (not_available),
# so that an editor shows them as coming and an agent does not plan with them.
# The engine sets up async sets (a set of one member so far) and Galera sets
# on containers, and their MariaDB servers.
AVAILABLE_KINDS = frozenset({KIND_ASYNC, KIND_GALERA})
AVAILABLE_COMPONENTS = frozenset({MARIADB, AGENT, MONITORING, WORKBENCH})

# The monitoring components: no member of a set, added to a node and taken
# from it without the node being made again. Each is several services on its
# node, the main one - named as the component is - first.
SERVICES = {AGENT: ("agent", "agent_node", "agent_mariadb"),
            MONITORING: ("monitoring", "monitoring_collector", "monitoring_grafana")}
MONITORING_COMPONENTS = tuple(SERVICES)
DEFAULT_INTERVAL = 15
# What a node with the Workbench needs at least.
WORKBENCH_MEMORY_GB = 4
WORKBENCH_DISK_GB = 16
# Names no user of it can have: accounts and groups its node has already, for which it makes no account of a user.
WORKBENCH_RESERVED_USERS = frozenset("""
    adm audio backup bin cdrom crontab daemon dba dialout dip disk fax floppy games input irc kmem kvm list mail man
    mariadb-dba-monitor messagebus mysql news nobody nogroup operator plugdev polkitd proxy render root sasl sgx shadow
    src sshd ssl-cert staff sudo sync sys systemd-journal systemd-network systemd-resolve systemd-timesync tape tty
    users utmp uucp video voice workbench www-data""".split())
DEFAULT_RETENTION_DAYS = 15

# --- Targets -------------------------------------------------------------------

VENDOR_CONTAINER = "container"
VENDOR_MARIADB_CLOUD = "mariadb_cloud"

_COUNT = field("Nodes", "How many nodes the group has on this target, in place of the design's count.",
               sf.INTEGER, minimum=1)
# A setting with ``fixed_while_deployed`` places a deployment; it cannot
# change while the target has one.
_PROJECT = field("Project", "The vendor project whose API key is used.", min_length=1,
                 fixed_while_deployed=True)
# A host this machine reaches the nodes through over SSH, where it does not
# reach their addresses itself (a VPN routing only the vendor's hosts). It
# may change while deployed: it is how this machine gets there, not where
# the nodes are.
_JUMP_HOST = field("Jump host", "An SSH host to reach the nodes through, as `[user@]host[:port]`, where this "
                   "machine does not reach their addresses itself; logged in with the same keys as the nodes.",
                   min_length=1, format=sf.FORMAT_SSH_HOST)
_OS_UPDATES = field("Security updates", "Whether each node installs Debian's security updates daily, which it does "
                    "without it. One node of a set goes first, and the others follow while its server answers; "
                    "MariaDB is not restarted.", sf.BOOLEAN)
WINDOW_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# A DNS name of two parts or more.
_HOST_NAME = r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]"
# What a target whose nodes are VMs says of the Workbench on one of them.
_WORKBENCH_SETTINGS = {
    "restart_window": field("Restart window", "When the management node runs `update_os` every week, as `Sun 03:00` in "
                            "its own time: servers and nodes whose installed security updates need it restart then, one "
                            "at a time. Never by itself without it. It takes a `workbench` with `managers`.",
                            pattern=rf"({'|'.join(WINDOW_DAYS)}) ([01][0-9]|2[0-3]):[0-5][0-9]", max_length=9),
    "workbench_host": field("Workbench host name", "The name users reach the `workbench` by, such as "
                            "`workbench.example.lan`; the network's DNS, or each user's hosts file, leads it and "
                            "`webview.` before it to the node. The node's name below `.internal` without it.",
                            max_length=64, pattern=_HOST_NAME),
}

_CLOUD_SETTINGS = {
    "project": _PROJECT,
    "location": field("Location", "Where the nodes run.", min_length=1, required=True,
                      fixed_while_deployed=True),
    "network": field("Network", "The private network range.", format=sf.FORMAT_CIDR, min_length=1,
                     required=True, fixed_while_deployed=True),
    "ssh_sources": field("SSH sources", "The addresses allowed to reach SSH and HTTPS.", sf.LIST,
                         format=sf.FORMAT_IP_OR_CIDR, min_length=1, required=True),
    "private_nodes": field("Private nodes", "Reserved: database nodes without a public address.",
                           sf.BOOLEAN),
    "jump_host": _JUMP_HOST,
    "os_updates": _OS_UPDATES,
    **_WORKBENCH_SETTINGS,
}
_CLOUD_GROUP_SETTINGS = {
    "count": _COUNT,
    "size": field("Size", "The vendor's VM size for the group's nodes.", min_length=1, required=True),
    "volume": field("Volume", "The data volume's size in GB; the VM's disk without one.", sf.INTEGER,
                    minimum=1),
}

# A target on Proxmox VE (topology-manager-analysis.md, section 7.1, the LAN
# layout): its nodes are system containers on the cluster's hosts, on the
# user's network, with no private network and no firewall of their own.
_PROXMOX_SETTINGS = {
    "project": _PROJECT,
    "locations": field("Hosts", "The cluster's nodes (hosts) the database and management nodes are spread "
                       "over - a new node goes to the one with the fewest; every online host without "
                       "them.", sf.LIST, min_length=1),
    "jump_host": {**_JUMP_HOST, "description": _JUMP_HOST["description"] + (
        " With a `private_network` the gateway is the way to the other nodes: this is then where this machine "
        "reaches the gateway, as `host[:port]`, such as a forwarded port, where that is not its own address.")},
    "private_network": field("Private network", "The cluster's virtual network (VNet) the nodes are on. Only the "
                             "gateway's node is on the hosts' network too: the others reach the outside, and are "
                             "reached, through it. Without it every node is on the hosts' network.",
                             min_length=1, fixed_while_deployed=True),
    "gateway": field("Gateway", "The group whose one node is the private network's gateway; the group hosting "
                     "`monitoring` without it.", min_length=1, fixed_while_deployed=True),
    "internet": field("Internet access", "Whether the nodes of the `private_network` reach the outside through the "
                      "gateway. Without it a new network is closed, and one deployed before stays as it is: the nodes "
                      "get every package from the gateway's repository.", sf.BOOLEAN),
    "debian_mirror": field("Debian mirror", "Where the nodes' Debian packages come from in place of Debian's own "
                           "archive, as `http://<host>[:<port>]`: a mirror with the folders `/debian` and "
                           "`/debian-security`. On a `private_network` only the gateway needs to reach it.",
                           pattern=debian.MIRROR_PATTERN, max_length=200),
    "os_updates": _OS_UPDATES,
    **_WORKBENCH_SETTINGS,
}
_PROXMOX_GROUP_SETTINGS = {
    "count": _COUNT,
    "size": field("Size", "Cores and memory, such as 2c-4g.", min_length=1, required=True),
    "disk_gb": field("Disk", "The size of each node's disk in GB, its data included.", sf.INTEGER,
                     minimum=2),
}

# The vendors a target can name. Each has the fields of the target's own
# settings and of its groups.<group> entries - a field with ``required`` is
# one the target cannot be deployed without - whether its nodes need a
# public SSH key, and whether it is ``managed``: a service the vendor runs,
# on which the topology manager runs no actions. A vendor whose nodes the
# provisioner creates names the ``image`` they are made from: Debian 13 on
# every vendor, the one OS the engine supports (topology-manager-analysis.md,
# sections 6.4 and 7) - on containers the base of the node image built from
# the server package. ``target_endpoint`` says the target's ``endpoint``
# setting is where its vendor is (the container engine), as a key's stored
# endpoint is for a vendor that ``needs_endpoint``. A ``local``
# vendor's deployments belong to one machine: the project file does not name
# them (topology-manager-analysis.md, section 5).
# What a container target publishes where it names no ``publish``: MariaDB,
# from host port 3310 on - one port per node hosting it, in order - so that
# it keeps clear of a server of this machine on 3306 - and Grafana, where
# the topology hosts `monitoring`, from 3300 on.
DEFAULT_PUBLISH = {"mariadb": 3310, "monitoring": 3300}

# The components the engine installs on a node from a product of the package repository, where no image has them.
_COMPONENT_PACKAGES = {WORKBENCH: layout.WORKBENCH}

VENDORS = {
    VENDOR_CONTAINER: {
        "settings": {
            "endpoint": field("Endpoint", "The container engine's endpoint; found automatically without one.",
                              min_length=1, fixed_while_deployed=True),
            "publish": field("Published ports", "The first host port to publish each component on, by "
                             "component; the nodes hosting it get that port and the next ones, on this machine "
                             "only. Without it MariaDB is published from 3310 on and Grafana (`monitoring`) from 3300 "
                             "on; `{}` publishes nothing.",
                             sf.DICT, default=DEFAULT_PUBLISH),
        },
        "group_settings": {"count": _COUNT},
        "ssh_key": False,
        "managed": False,
        "image": "debian:13-slim",
        "target_endpoint": True,
        "local": True,
    },
    "hetzner": {"settings": _CLOUD_SETTINGS, "group_settings": _CLOUD_GROUP_SETTINGS, "ssh_key": True,
                "managed": False, "image": "debian-13", "component_packages": _COMPONENT_PACKAGES},
    "upcloud": {"settings": _CLOUD_SETTINGS, "group_settings": _CLOUD_GROUP_SETTINGS, "ssh_key": True,
                "managed": False, "image": "Debian GNU/Linux 13 (Trixie)",
                "component_packages": _COMPONENT_PACKAGES},
    "proxmox": {"settings": _PROXMOX_SETTINGS, "group_settings": _PROXMOX_GROUP_SETTINGS, "ssh_key": True,
                "managed": False, "image": "debian-13-standard",
                # what a node hosting the component is made from instead, with the component installed
                "component_images": {WORKBENCH: "debian-13-mariadb-shell-workbench"}},
    VENDOR_MARIADB_CLOUD: {
        "settings": {
            "project": _PROJECT,
            "service": field("Service", "The name of the existing managed service.", min_length=1,
                             required=True, fixed_while_deployed=True),
        },
        "group_settings": {},
        "ssh_key": False,
        "managed": True,
    },
}

# --- Server options --------------------------------------------------------------

# Server options the engine sets itself (the replication and Galera
# configuration, the TLS setting, where the server listens and keeps its
# data), which sets.<set>.options must leave alone. Spelled with
# underscores; a dash in a given option counts as one.
ENGINE_OPTIONS = frozenset({
    "basedir", "bind_address", "binlog_format", "datadir", "default_storage_engine",
    "gtid_domain_id", "gtid_strict_mode", "innodb_autoinc_lock_mode",
    "log_basename", "log_bin", "log_replica_updates", "log_slave_updates",
    "port", "read_only", "require_secure_transport", "server_id", "socket",
    "sync_binlog",
})
ENGINE_OPTION_PREFIXES = ("rpl_semi_sync_", "ssl_", "wsrep_")
# The prefixes the server takes before an option's name: `loose-` before any,
# then one that sets a boolean (`skip-log-bin`) or the most a session may set.
_SERVER_OPTION_PREFIXES = ("enable_", "disable_", "skip_", "maximum_")


def is_engine_option(name: str) -> bool:
    """Whether the engine owns a server option, whichever way it is spelled."""
    name = str(name).strip().lower().replace("-", "_")
    name = name.removeprefix("loose_")
    names = [name] + [name[len(p):] for p in _SERVER_OPTION_PREFIXES if name.startswith(p)]
    return any(n in ENGINE_OPTIONS or n.startswith(ENGINE_OPTION_PREFIXES) for n in names)


def fixed_while_deployed(vendor) -> set:
    """The target settings that cannot change while a target on a vendor has
    a deployment: the vendor itself, and the settings that place it."""
    settings = VENDORS.get(vendor, {}).get("settings", {}) if isinstance(vendor, str) else {}
    return {"vendor"} | {key for key, details in settings.items() if details.get("fixed_while_deployed")}


def is_managed(vendor) -> bool:
    """Whether a target's vendor runs the service itself, so that the
    topology manager runs no actions on it."""
    return isinstance(vendor, str) and bool(VENDORS.get(vendor, {}).get("managed"))


def can_provision(vendor) -> bool:
    """Whether the provisioner creates a target's nodes at the vendor - VMs
    or containers - from the image the catalog names for it."""
    return isinstance(vendor, str) and bool(VENDORS.get(vendor, {}).get("image"))


def component_image(vendor, components) -> str | None:
    """What a node with one of these components is made from at a vendor in
    place of its image, as the component comes installed in it; None where
    that is the vendor's image."""
    images = VENDORS.get(vendor, {}).get("component_images", {}) if isinstance(vendor, str) else {}
    return next((image for component, image in images.items() if component in components), None)


def component_package(vendor, component) -> str | None:
    """The product of the package repository a component is installed from on
    a vendor's nodes; None where it comes another way, or not at all."""
    packages = VENDORS.get(vendor, {}).get("component_packages", {}) if isinstance(vendor, str) else {}
    return packages.get(component)


def has_workbench(vendor) -> bool:
    """Whether the Workbench can run on a vendor's nodes."""
    return bool(component_image(vendor, (WORKBENCH,)) or component_package(vendor, WORKBENCH))


def installs_packages(vendor) -> bool:
    """Whether a target's nodes are VMs the engine installs programs on from
    their packages; containers run the publishers' images."""
    return can_provision(vendor) and not is_local(vendor)


def target_endpoint(vendor) -> bool:
    """Whether a target's ``endpoint`` setting is where its vendor is."""
    return isinstance(vendor, str) and bool(VENDORS.get(vendor, {}).get("target_endpoint"))


def is_local(vendor) -> bool:
    """Whether a target's deployments belong to the machine that made them,
    so that the project file does not name them for colleagues."""
    return isinstance(vendor, str) and bool(VENDORS.get(vendor, {}).get("local"))


def has_projects(vendor) -> bool:
    """Whether a target on a vendor lives in a vendor project, which deleting
    its deployment has to name."""
    return isinstance(vendor, str) and "project" in VENDORS.get(vendor, {}).get("settings", {})


def monitoring_component(service) -> str | None:
    """The monitoring component a service belongs to - ``agent_node`` to
    ``agent`` -; None for any other component's."""
    return next((component for component, services in SERVICES.items() if service in services), None)
