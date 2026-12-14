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

"""MariaDB Cloud: managed MariaDB services, through its REST API.

The API is documented at https://apidocs.skysql.com (Swagger 2.0, served
as openapi.json there). What this plugin relies on:

* Base URL ``https://api.skysql.com``, the API key in the ``X-API-Key``
  header. A key belongs to a user and reaches every project of the user's
  organization, so the dba plugin's projects are labels here (see
  ``native_projects``).
* A user in several organizations picks one with the ``X-MDB-Org`` header
  (the organization's id); without it the API works in the user's default
  (primary) organization. The header is sent where an organization is
  stored with the key (``supports_organization``).
* ``/provisioning/v1/services`` lists (GET) and creates (POST) services;
  ``/provisioning/v1/services/{id}`` reads (GET) and deletes (DELETE) one.
  A service carries a ``tags`` dict of strings, which is where the labels,
  the ``dba_project`` one among them, are kept.
* The listings page by token: ``page_size`` (at most 100) and
  ``page_token`` in the query, the next page's token in the
  ``X-SkySQL-Page-Token-Next`` response header, the body a plain list.
* Errors are ``{"code": <status>, "errors": [{"error", "message", "type"}]}``,
  which the shared REST client already reads.

A service's default database credentials (``/security/credentials``) are
read only by :meth:`connection_credentials`, for code in this process that
stores the password in the secret store - the MCP plugin, storing a
connection to a service it created. No function returns them: what a function
returns may end up in an agent's transcript.
"""

# cSpell:ignore mysqlsh MariaDB skysql maxscale nlb privatelink privateconnect

import datetime
import functools
import ipaddress
import re
import urllib.parse

from dba_plugin.dba_core.lib import object_types as types, rest_client, vendor as v, vendors
from dba_plugin.dba_core.lib import settings_fields as sf
from dba_plugin.dba_core.lib.general import DbaError, SettingError

API_URL = "https://api.skysql.com"
PROVISIONING = "/provisioning/v1"

# The response header carrying the token of the next page of a listing.
PAGE_TOKEN_HEADER = "X-SkySQL-Page-Token-Next"
PAGE_SIZE = 100

# The request header naming the organization a request works in.
ORGANIZATION_HEADER = "X-MDB-Org"

# The service type of a topology that names none, and of a new service whose
# topology MariaDB Cloud does not list, unless vendor_settings names one.
DEFAULT_SERVICE_TYPE = "transactional"

# The service types whose topologies are offered. Each topology names its
# service type, and a new service gets the one of its topology. The API
# refuses a service_type filter with an underscore, so the topologies are
# listed unfiltered and kept by this. Serverless services have no sizes.
SERVERLESS_SERVICE_TYPE = "transactional_serverless"
SERVICE_TYPES = (DEFAULT_SERVICE_TYPE, SERVERLESS_SERVICE_TYPE)

# A service in this status is gone; the API may still list it for a while.
RETIRED = "retired"

# Who may connect to a service created without allowed_ips: anyone, the
# password guarding it. An empty allowed_ips lets nobody connect.
DEFAULT_ALLOWED_IPS = ["0.0.0.0/0"]


def _iso_time(epoch):
    """An epoch time in seconds (or milliseconds) as ISO 8601, or None."""
    if not isinstance(epoch, (int, float)) or epoch <= 0:
        return None
    if epoch > 1e12:
        epoch = epoch / 1000
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


def _value(value):
    """A value for an object's properties: empty strings and lists are None."""
    return None if value in ("", [], {}) else value


def _endpoints(service: dict) -> list:
    """A service's endpoints, compactly: where to connect and who may."""
    compact = []
    for endpoint in service.get("endpoints") or []:
        if not isinstance(endpoint, dict):
            continue
        entry = {
            "name": endpoint.get("name"),
            "fqdn": endpoint.get("fqdn"),
            "mechanism": endpoint.get("mechanism"),
            "visibility": endpoint.get("visibility"),
            "ports": {
                port.get("name") or port.get("purpose"): port.get("port")
                for port in endpoint.get("ports") or []
                if isinstance(port, dict)
            },
            "allowed_ips": [
                item.get("ip")
                for item in endpoint.get("allow_list") or []
                if isinstance(item, dict) and item.get("ip")
            ],
        }
        compact.append({key: value for key, value in entry.items() if _value(value) is not None})
    return compact


def _amount(text) -> float:
    """The number in a size's cpu or ram text, e.g. 8 for '8 GB'; unknown sorts last."""
    match = re.search(r"\d+(?:\.\d+)?", str(text or ""))
    return float(match.group()) if match else float("inf")


def _offered(size) -> bool:
    """Whether a size of a listing can be chosen: it has a name and is not inactive."""
    return isinstance(size, dict) and bool(size.get("name")) and size.get("is_active") is not False


def _whole_numbers(listed) -> list:
    """The whole numbers of an options answer's list; anything else, none."""
    if not isinstance(listed, list):
        return []
    return [item for item in listed if isinstance(item, int) and not isinstance(item, bool)]


def _or_none(call):
    """A lookup's answer, or None where the API refused it."""
    try:
        return call()
    except rest_client.VendorApiError:
        return None


def _tags(tags) -> dict:
    """Labels as MariaDB Cloud tags, and back: a dict of strings."""
    if not isinstance(tags, dict):
        return {}
    return {str(key): "" if value is None else str(value) for key, value in tags.items()}


def _allow_list(allowed_ips) -> list:
    """The allowed_ips setting as the API's allow_list.

    A bare IP address becomes a /32 (or /128) network, as the API's allow
    list takes CIDR ranges; an entry may also be the API's own
    ``{"ip", "comment"}`` dict.
    """
    allow_list = []
    for item in v.as_list(allowed_ips):
        if isinstance(item, dict):
            ip, comment = str(item.get("ip") or "").strip(), item.get("comment")
        else:
            ip, comment = str(item).strip(), None
        if not ip:
            continue
        try:
            network = ipaddress.ip_network(ip, strict=False)
        except ValueError as e:
            raise SettingError(f"allowed_ips: '{ip}' is no IP address or CIDR range.", "allowed_ips") from e
        entry = {"ip": str(network)}
        if comment:
            entry["comment"] = str(comment)
        allow_list.append(entry)
    return allow_list


@vendors.register
class MariadbCloud(v.Vendor):
    """MariaDB Cloud, MariaDB's own DBaaS."""

    name = "mariadb_cloud"
    display_name = "MariaDB Cloud"
    feature_sets = (types.MANAGED_SERVICE,)
    # A key is a user's and reaches every MariaDB Cloud project of the
    # organization, so one key serves every dba project and the services
    # of a dba project are found by their dba_project tag.
    native_projects = False
    api_key_help = (
        "Generate a MariaDB Cloud API key at https://app.skysql.com/user-profile/api-keys "
        "(the portal's user profile, API Keys)."
    )
    # A user in several organizations reaches each with the same key: the
    # organization stored with it goes into the X-MDB-Org header, and none
    # stored the API works in the user's default (primary) organization.
    supports_organization = True

    settings_fields = {
        types.MANAGED_MARIADB_SERVICES: {
            "size": {"is_updatable": True},
            # MariaDB Cloud takes only the node counts and storage sizes it
            # lists for the topology (object_info node_counts, storage_sizes)
            "nodes": {
                "is_updatable": True,
                "description": "The number of nodes: one of the counts MariaDB Cloud offers "
                "for the topology (see object_info 'node_counts').",
                "choices_from": {"info": "node_counts"},
                "strict": True,
                "filter": [{"setting": "topology", "detail": "topologies"}],
            },
            "storage_gb": {
                "is_updatable": True,
                "description": "The storage size in GB: one of the sizes MariaDB Cloud lists "
                "for the topology (see object_info 'storage_sizes').",
                "choices_from": {"info": "storage_sizes"},
                "strict": True,
                "filter": [{"setting": "topology", "detail": "topologies"}],
            },
            "allowed_ips": {
                "is_updatable": True,
                "default": DEFAULT_ALLOWED_IPS,
                "description": "The IP addresses or CIDR ranges allowed to connect: a bare "
                "address is a /32 (or /128) range. An entry may also be {ip, comment}. "
                f"Not given at creation, anyone may connect ({', '.join(DEFAULT_ALLOWED_IPS)}), the "
                "password guarding the service; an empty list lets nobody connect.",
                "item_fields": {
                    "ip": sf.field("Address", "The IP address or CIDR range.",
                                   format=sf.FORMAT_IP_OR_CIDR, required=True),
                    "comment": sf.field("Comment", "What the entry is for."),
                },
            },
            "ssl_enabled": sf.field(
                "SSL/TLS",
                "Whether clients connect with SSL/TLS.",
                sf.BOOLEAN, group="security", default=True, advanced=True,
            ),
        },
    }
    settings_order = {
        types.MANAGED_MARIADB_SERVICES: (
            "name", "provider", "location", "topology", "version", "size", "nodes", "storage_gb",
        ),
    }

    create_settings = {
        types.MANAGED_MARIADB_SERVICES: {"required": ("name", "provider", "location", "topology")},
    }

    @staticmethod
    def _check_managed_mariadb_services(settings) -> None:
        """What a service's settings must be, before any request, beyond their fields."""
        if not isinstance(settings["vendor_settings"].get("tags") or {}, dict):
            raise SettingError("vendor_settings tags must be a dict.", "vendor_settings")

    @staticmethod
    def _check_update_managed_mariadb_services(settings) -> None:
        """A running service scales one way at a time, and refuses a change while it scales."""
        scaling = [key for key in ("size", "nodes", "storage_gb") if key in settings]
        if len(scaling) > 1:
            raise SettingError(
                "MariaDB Cloud changes one of size, nodes and storage_gb at a time: change "
                f"{' and '.join(scaling)} one after the other, each once the service is ready again.",
                scaling,
            )

    def create_client(self):
        headers = {"X-API-Key": self.api_key}
        if self.organization:
            headers[ORGANIZATION_HEADER] = self.organization
        return rest_client.RestClient(self.display_name, API_URL, headers=headers)

    # --- Helpers ----------------------------------------------------------

    def _get_all(self, path: str, params=None) -> list:
        """Every item of a listing paged with a token, which comes in a header."""

        def page(token):
            query = {**(params or {}), "page_size": PAGE_SIZE}
            if token:
                query["page_token"] = token
            body, headers = self.client.get_with_headers(path, params=query)
            if isinstance(body, list):
                batch = body
            elif isinstance(body, dict):
                # Not documented, but tolerated: a body wrapping its items.
                batch = body.get("items") or body.get("data") or []
            else:
                batch = []
            return batch, (headers.get(PAGE_TOKEN_HEADER) or None) if batch else None

        return v.paginate(page)

    def _topologies(self, offered_only: bool = True) -> list:
        """The topologies, each naming its service_type: of the service types
        offered, or - without ``offered_only`` - every one MariaDB Cloud lists."""
        topologies = [
            {**topology, "service_type": topology.get("service_type") or DEFAULT_SERVICE_TYPE}
            for topology in self._get_all(f"{PROVISIONING}/topologies")
            if isinstance(topology, dict) and topology.get("name")
        ]
        if not offered_only:
            return topologies
        return [topology for topology in topologies if topology["service_type"] in SERVICE_TYPES]

    def _service_type(self, topology: str, vendor_settings: dict) -> str:
        """The service type of a new service: its topology's.

        A service_type in vendor_settings is taken as given where MariaDB
        Cloud does not list the topology, and refused where it contradicts
        the topology's. Topologies and service types are compared ignoring
        case, as the topology setting is checked.
        """
        given = _value(str(vendor_settings.get("service_type") or ""))
        listed = {
            str(item["name"]).lower(): item["service_type"] for item in self._topologies(offered_only=False)
        }.get(topology.lower())
        if given and listed and given.lower() != str(listed).lower():
            raise SettingError(
                f"The topology '{topology}' is of the service type '{listed}', not '{given}': "
                "leave service_type out of vendor_settings, or choose a topology of that type.",
                ["topology", "vendor_settings"],
            )
        return listed or given or DEFAULT_SERVICE_TYPE

    def _topology_options(self, topology: str, kind: str) -> dict:
        """A topology's ``nodes`` or ``storage-sizes`` options for the organization's tier, or {}."""
        answer = self.client.get(f"{PROVISIONING}/topologies/{urllib.parse.quote(topology, safe='')}/{kind}")
        return answer[0] if isinstance(answer, list) and answer and isinstance(answer[0], dict) else {}

    def _topology_choices(self, names: list) -> tuple:
        """The node counts and storage sizes the named topologies are offered, each naming
        the topologies that take it - a node count also those it is the default of.

        Every topology's two option lists are asked for side by side; one that fails
        offers nothing.
        """
        answers = v.parallel(*(
            functools.partial(_or_none, functools.partial(self._topology_options, name, kind))
            for name in names for kind in ("nodes", "storage-sizes")
        ))
        node_counts, storage_sizes = {}, {}
        for name, nodes, storage in zip(names, answers[0::2], answers[1::2]):
            nodes, storage = nodes or {}, storage or {}
            for count in _whole_numbers(nodes.get("nodes")):
                entry = node_counts.setdefault(count, {
                    "name": count, "description": f"{count} node{'s' if count > 1 else ''}",
                    "topologies": [], "default_for": [],
                })
                entry["topologies"].append(name)
                if nodes.get("default_nodes") == count:
                    entry["default_for"].append(name)
            for gb in _whole_numbers(storage.get("storage_sizes")):
                storage_sizes.setdefault(
                    gb, {"name": gb, "description": f"{gb} GB", "topologies": []}
                )["topologies"].append(name)
        return (
            [node_counts[count] for count in sorted(node_counts)],
            [storage_sizes[gb] for gb in sorted(storage_sizes)],
        )

    def _default_storage(self, topology: str):
        sizes = _whole_numbers(self._topology_options(topology, "storage-sizes").get("storage_sizes"))
        return min(sizes) if sizes else None

    def _default_size(self, topology: str, provider: str, architecture=None):
        """The active size with the least memory, then CPUs, for a topology on a provider."""
        query = {"type": "server", "topology": topology, "provider": provider}
        if architecture:
            query["architecture"] = architecture
        sizes = [size for size in self._get_all(f"{PROVISIONING}/sizes", query) if _offered(size)]
        smallest = min(sizes, key=lambda size: (_amount(size.get("ram")), _amount(size.get("cpu"))), default=None)
        return smallest["name"] if smallest else None

    def _defaults(self, body: dict) -> dict:
        """What a dedicated service needs that the request leaves out: the topology's
        default nodes, its smallest storage size and the smallest size offered.

        Serverless services need none of them. The lookups run side by side; one
        that finds nothing, or fails, leaves its field out for the API to answer.
        """
        if str(body["service_type"]).lower() == SERVERLESS_SERVICE_TYPE:
            return {}
        # MariaDB Cloud names its topologies in lower case; the setting ignores case
        topology = str(body["topology"]).lower()
        lookups = {
            "nodes": lambda: self._topology_options(topology, "nodes").get("default_nodes"),
            "storage": lambda: self._default_storage(topology),
            "size": lambda: self._default_size(topology, body["provider"], body.get("architecture")),
        }
        missing = {key: lookup for key, lookup in lookups.items() if _value(body.get(key)) is None}
        found = v.parallel(*(functools.partial(_or_none, lookup) for lookup in missing.values()))
        return {key: value for key, value in zip(missing, found) if value is not None}

    @staticmethod
    def _service(service: dict) -> dict:
        """A service as a dba object. It carries no credentials."""
        storage = service.get("storage_volume") or {}
        return v.make_object(
            types.MANAGED_MARIADB_SERVICES,
            service.get("id"),
            service.get("name"),
            status=service.get("status"),
            location=service.get("region"),
            labels=_tags(service.get("tags")),
            created=_iso_time(service.get("created_on")),
            vendor_type="service",
            service_type=_value(service.get("service_type")),
            topology=_value(service.get("topology")),
            version=_value(service.get("version")),
            size=_value(service.get("size")),
            nodes=service.get("nodes"),
            provider=_value(service.get("provider")),
            architecture=v.architecture(_value(service.get("architecture"))),
            tier=_value(service.get("tier")),
            storage_gb=storage.get("size"),
            volume_type=_value(storage.get("volume_type")),
            maxscale_nodes=service.get("maxscale_nodes") or None,
            fqdn=_value(service.get("fqdn")),
            endpoints=_value(_endpoints(service)),
            ssl_enabled=service.get("ssl_enabled"),
            mariadb_cloud_project_id=_value(service.get("project_id")),
            errors=_value(service.get("errors")),
        )

    # --- managed_mariadb_services -----------------------------------------

    def _list_managed_mariadb_services(self) -> list:
        return [
            self._service(service)
            for service in self._get_all(f"{PROVISIONING}/services")
            if isinstance(service, dict) and service.get("status") != RETIRED
        ]

    def _info_managed_mariadb_services(self) -> dict:
        """What can be created. MariaDB Cloud prices by billing offering,
        not by size, so no prices are reported here. The node counts and
        storage sizes are asked for per topology, once the topologies are known."""

        def topologies_and_choices():
            listed = sorted(self._topologies(), key=lambda topology: topology.get("order") or 0)
            return listed, self._topology_choices([topology.get("name") for topology in listed])

        # five independent listings, asked for side by side; the topologies'
        # node counts and storage sizes follow theirs without waiting for the rest
        size_list, version_list, (topology_list, (node_counts, storage_sizes)), provider_list, region_list = v.parallel(
            lambda: self._get_all(
                f"{PROVISIONING}/sizes", {"type": "server", "service_type": DEFAULT_SERVICE_TYPE}
            ),
            lambda: self._get_all(f"{PROVISIONING}/versions"),
            topologies_and_choices,
            lambda: self.client.get(f"{PROVISIONING}/providers") or [],
            lambda: self._get_all(f"{PROVISIONING}/regions"),
        )

        sizes = {}
        for size in size_list:
            if not _offered(size):
                continue
            entry = sizes.setdefault(
                size["name"],
                {
                    "name": size["name"],
                    "description": size.get("display_name"),
                    "cpu": size.get("cpu"),
                    "memory": size.get("ram"),
                    "providers": [],
                    "topologies": [],
                    "architectures": [],
                },
            )
            for key, field in (
                ("providers", "provider"),
                ("topologies", "topology"),
                ("architectures", "architecture"),
            ):
                value = v.architecture(size.get(field)) if field == "architecture" else size.get(field)
                if value and value not in entry[key]:
                    entry[key].append(value)

        versions = {}
        for version in version_list:
            if not version.get("name"):
                continue
            entry = versions.setdefault(
                version["name"],
                {
                    "name": version["name"],
                    "description": version.get("display_name") or version.get("version"),
                    "product": version.get("product"),
                    "default": bool(version.get("default")),
                    "topologies": [],
                },
            )
            entry["default"] = entry["default"] or bool(version.get("default"))
            if version.get("topology") and version["topology"] not in entry["topologies"]:
                entry["topologies"].append(version["topology"])

        topologies = [
            {
                "name": topology.get("name"),
                "description": topology.get("display_name"),
                "database": topology.get("database"),
                "storage_engine": topology.get("storage_engine"),
                "service_type": topology["service_type"],
                "default": bool(topology.get("is_default")),
            }
            for topology in topology_list
        ]

        providers = [
            {
                "name": provider.get("name"),
                "description": provider.get("display_name"),
                "default": bool(provider.get("default")),
                "storage_gb_min": provider.get("volume_size_min_gb"),
                "storage_gb_max": provider.get("volume_size_max_gb"),
            }
            for provider in provider_list
            if provider.get("name") and provider.get("active") is not False
        ]

        locations = [
            {
                "name": region.get("name"),
                "description": region.get("region"),
                "provider": region.get("provider"),
                "default": bool(region.get("default")),
            }
            for region in sorted(
                region_list,
                key=lambda region: (region.get("provider") or "", region.get("order") or 0),
            )
            if region.get("name") and region.get("is_available") is not False
        ]

        return {
            "sizes": list(sizes.values()),
            "versions": list(versions.values()),
            "topologies": topologies,
            "node_counts": node_counts,
            "storage_sizes": storage_sizes,
            "providers": providers,
            "locations": locations,
        }

    def _create_managed_mariadb_services(self, settings) -> dict:
        """Requests a new service and returns it as the API accepted it,
        typically ``pending_create``; it does not wait for it to be ready.
        Its service type is its topology's (see ``_service_type``); a dedicated
        one gets the nodes, storage and size it was not given (see ``_defaults``)."""
        settings = self.check_create_settings(types.MANAGED_MARIADB_SERVICES, settings)
        vendor_settings = dict(settings["vendor_settings"])

        body = {
            "name": str(settings["name"]),
            "service_type": self._service_type(str(settings["topology"]), vendor_settings),
            "provider": str(settings["provider"]).lower(),
            "region": str(settings["location"]),
            "topology": str(settings["topology"]),
            "ssl_enabled": True,
        }
        for key in ("version", "size"):
            if settings.get(key) not in (None, ""):
                body[key] = str(settings[key])
        # checked and made whole numbers by their fields
        if settings.get("nodes") is not None:
            body["nodes"] = settings["nodes"]
        if settings.get("storage_gb") is not None:
            body["storage"] = settings["storage_gb"]
        allowed_ips = settings.get("allowed_ips")
        body["allow_list"] = _allow_list(DEFAULT_ALLOWED_IPS if allowed_ips in (None, "") else allowed_ips)
        vendor_settings.pop("service_type", None)
        vendor_tags = vendor_settings.pop("tags", None) or {}
        body.update(vendor_settings)
        # The labels win over tags given in vendor_settings: the dba_project
        # one must survive, or the project would lose the service.
        tags = {**_tags(vendor_tags), **_tags(settings["labels"])}
        if tags:
            body["tags"] = tags
        body.update(self._defaults(body))

        created = self.client.post(f"{PROVISIONING}/services", json=body)
        if not isinstance(created, dict) or not created.get("id"):
            raise DbaError(
                f"{self.display_name} accepted the service '{body['name']}' but did not "
                "report it; list the services to find it."
            )
        return self._service(created)

    def _delete_managed_mariadb_services(self, obj: dict) -> dict:
        answer = self.client.delete(f"{PROVISIONING}/services/{obj['id']}")
        status = answer.get("status") if isinstance(answer, dict) else None
        return {"id": obj["id"], "status": status or "pending_delete"}

    def _update_managed_mariadb_services(self, obj: dict, settings) -> dict:
        service = f"{PROVISIONING}/services/{obj['id']}"
        if "allowed_ips" in settings:
            self.client.put(f"{service}/security/allowlist", json=_allow_list(settings["allowed_ips"]))
        if "size" in settings:
            self.client.post(f"{service}/size", json={"size": str(settings["size"])})
        if "nodes" in settings:
            self.client.post(f"{service}/nodes", json={"nodes": settings["nodes"]})
        if "storage_gb" in settings:
            self.client.patch(f"{service}/storage", json={"size": settings["storage_gb"]})
        # scaling goes on after the answer, and the service may look ready
        # for a while before it starts
        scaling = any(key in settings for key in ("size", "nodes", "storage_gb"))
        return {**obj, "status": "pending_scale"} if scaling else obj

    def _free_to_create_managed_mariadb_services(self, settings: dict) -> bool:
        """A serverless service at its smallest needs no consent to costs: it is
        pay-per-use - compute beyond MariaDB Cloud's monthly free allowance, storage
        by the GB-hour - with no fixed charge. Its topology's service type, as
        MariaDB Cloud lists it, must say serverless: a service_type given in
        vendor_settings counts for nothing here, so a topology not listed is billed
        whatever it claims. Its storage must be the smallest the topology lists (or
        left to MariaDB Cloud), since storage is billed by the GB. And
        vendor_settings, passed into the request over the checked settings, may not
        name another topology, nor a size, nodes or storage."""
        topology = str(settings["topology"])
        given = settings.get("vendor_settings") or {}
        if given.get("topology") is not None and str(given["topology"]).lower() != topology.lower():
            return False
        if any(key in given for key in ("size", "nodes", "storage")):
            return False
        if str(self._service_type(topology, {})).lower() != SERVERLESS_SERVICE_TYPE:
            return False
        storage = settings.get("storage_gb")
        return storage is None or storage == self._default_storage(topology)

    @staticmethod
    def _free_managed_mariadb_services(obj: dict) -> bool:
        return str((obj.get("properties") or {}).get("service_type") or "").lower() == SERVERLESS_SERVICE_TYPE

    @staticmethod
    def _address_managed_mariadb_services(obj: dict):
        """The service's host and its read-write port, or None before it has them."""
        properties = obj.get("properties") or {}
        endpoints = properties.get("endpoints") or []
        # a public endpoint first: a private one is reachable only from the peered network
        endpoints = sorted(endpoints, key=lambda endpoint: endpoint.get("visibility") not in (None, "public"))
        for endpoint in endpoints:
            host = endpoint.get("fqdn") or properties.get("fqdn")
            ports = endpoint.get("ports") or {}
            port = ports.get("readwrite") or next(iter(ports.values()), None)
            if host and port:
                return {"host": host, "port": port}
        return None

    def _credentials_managed_mariadb_services(self, obj: dict):
        answer = self.client.get(f"{PROVISIONING}/services/{obj['id']}/security/credentials")
        if not isinstance(answer, dict) or not answer.get("username") or answer.get("password") is None:
            return None
        return {"user": answer["username"], "password": answer["password"]}

    def _status_managed_mariadb_services(self, obj: dict) -> dict:
        return self._service(self.client.get(f"{PROVISIONING}/services/{obj['id']}"))
