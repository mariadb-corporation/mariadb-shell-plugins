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
#
# Translated from mariadb-operator, pkg/galera/config/config.go,
# kv_option.go and provider_options.go
# (https://github.com/mariadb-operator/mariadb-operator), at the commit named
# in operator/UPSTREAM. Copyright (c) 2023 MariaDB plc, MIT licence; see
# operator/LICENSE.

"""A Galera node's server configuration: the ``[mariadb]`` options that
make it a member of its cluster, the provider's options and, with TLS, the
``[sst]`` group of the state transfer scripts.

What upstream takes from Kubernetes objects is given here: the members'
addresses, the node's name and private address, the provider library of
the server package on the node (analysis section 6.5) and the set's TLS
setting with the files the deployment's certificate authority issued
(contract section 10.3). The state transfer is ``mariabackup`` unless asked
otherwise: an ``rsync`` transfer to a node running as root fails on the
released servers (MDEV-40688), and the package has no ``mariadb-dump``.

A file with ``sst_password`` holds a secret: it goes on the node with mode
0600, as ``NodeAccess.put_file`` writes by default.

Unlike upstream, ``bind_address`` can be left out (``bind_address=None``):
the engine binds a node to its private address on VMs (decided
2026-12-23) and writes that line itself.
"""

# cSpell:ignore MariaDB wsrep mariabackup gcomm galera libgalera smm gmcast tcert tkey tca autoinc
# cSpell:ignore InnoDB mysqldump

import ipaddress
import posixpath
import re
from typing import Optional

from dba_plugin.dba_core.lib.cluster.go_text import scan_lines, trim_space
from dba_plugin.dba_core.lib.general import DbaError, is_int
from dba_plugin.dba_core.lib.topology import catalogue as cat

# The ports Galera listens on: group communication, incremental and full state transfer.
CLUSTER_PORT = 4567
IST_PORT = 4568
SST_PORT = 4444

# The provider library in the Linux sandbox server package, relative to its root.
PROVIDER_LIBRARY = "lib/libgalera_smm.so"

SST_MARIABACKUP = "mariabackup"
SST_RSYNC = "rsync"
# The state transfer methods the server package ships (no mysqldump: it has no mariadb-dump).
SST_METHODS = (SST_MARIABACKUP, SST_RSYNC)

NODE_ADDRESS_KEY = "wsrep_node_address"
SST_RECEIVE_ADDRESS_KEY = "wsrep_sst_receive_address"
PROVIDER_OPTIONS_KEY = "wsrep_provider_options"
OPT_IST_RECEIVE_ADDRESS = "ist.recv_addr"
OPT_GMCAST_LISTEN_ADDRESS = "gmcast.listen_addr"
OPT_SOCKET_SSL = "socket.ssl"
OPT_SOCKET_SSL_CERT = "socket.ssl_cert"
OPT_SOCKET_SSL_KEY = "socket.ssl_key"
OPT_SOCKET_SSL_CA = "socket.ssl_ca"
OPT_SOCKET_DYNAMIC = "socket.dynamic"
# The provider options the engine sets itself; ``provider_options`` may not.
ENGINE_PROVIDER_OPTIONS = frozenset({
    OPT_IST_RECEIVE_ADDRESS, OPT_GMCAST_LISTEN_ADDRESS, OPT_SOCKET_SSL, OPT_SOCKET_SSL_CERT, OPT_SOCKET_SSL_KEY,
    OPT_SOCKET_SSL_CA, OPT_SOCKET_DYNAMIC,
})

_PROVIDER_OPTIONS_DELIMITER = ";"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_PATH = re.compile(r"(/[A-Za-z0-9._-]+)+")
# What a value may not hold: it would end the quoted value or its line, or be read as an escape.
_UNSAFE = re.compile(r'["\\\r\n]')


def provider_path(package_root: str) -> str:
    """The provider library of a server package installed on a node.

    Args:
        package_root (str): The package's directory on the node.
    """
    if not isinstance(package_root, str) or not package_root.startswith("/"):
        raise DbaError(f"A server package on a node is named by its absolute path, not {package_root!r}.")
    return posixpath.join(package_root, PROVIDER_LIBRARY)


def _ip(address):
    # ip_address() takes a number as well (5 is 0.0.0.5), and an IPv6 address
    # with a zone (fe80::1%eth0), which upstream's net.ParseIP does not.
    try:
        if not isinstance(address, str) or "%" in address:
            raise ValueError
        return ipaddress.ip_address(address)
    except ValueError:
        raise DbaError(f"{address!r} is no IP address.") from None


# operator: pkg/galera/config/config.go wrapIPAddress
def _wrapped(address: str) -> str:
    return address if _ip(address).version == 4 else f"[{address}]"


# operator: pkg/galera/config/config.go thisHostIP
def _any_address(address: str) -> str:
    return "0.0.0.0" if _ip(address).version == 4 else "::"


# operator: pkg/galera/config/config.go getSSTReceiveAddress
def _sst_receive_address(address: str) -> str:
    return f"{_wrapped(address)}:{SST_PORT}"


# operator: pkg/galera/config/config.go getGmcastListenAddress
def _gmcast_listen_address(address: str) -> str:
    return f"tcp://{_wrapped(_any_address(address))}:{CLUSTER_PORT}"


# operator: pkg/galera/config/config.go getISTReceiveAddress
def _ist_receive_address(address: str) -> str:
    return f"{_wrapped(address)}:{IST_PORT}"


# operator: pkg/galera/config/kv_option.go kvOption.marshal
def option_line(key: str, value: str, quoted: bool) -> str:
    """One ``key=value`` line of an option file, the value in double quotes
    if ``quoted``.

    Args:
        key (str): The option.
        value (str): Its value.
        quoted (bool): Whether to quote the value.
    """
    return f'{key}="{value}"' if quoted else f"{key}={value}"


# operator: pkg/galera/config/kv_option.go kvOption.unmarshal
def parse_option_line(text: str) -> tuple:
    """``(key, value, quoted)`` from one ``key=value`` line, the value's
    double quotes removed.

    Args:
        text (str): The line.

    Raises:
        DbaError: It is empty or has no ``=``.
    """
    text = trim_space(text)
    if not text:
        raise DbaError("An option was expected and the line is empty.")
    if "=" not in text:
        raise DbaError(f"{text!r} is no option: it has no `=`.")
    key, value = (trim_space(part) for part in text.split("=", 1))
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return key, value[1:-1], True
    return key, value, False


# operator: pkg/galera/config/provider_options.go providerOptions.marshal
def provider_options_text(options: dict) -> str:
    """The value of ``wsrep_provider_options``: the options sorted by name,
    separated by ``;``.

    Args:
        options (dict): The options and their values.
    """
    return _PROVIDER_OPTIONS_DELIMITER.join(option_line(k, options[k], False) for k in sorted(options))


# operator: pkg/galera/config/provider_options.go providerOptions.unmarshal
def parse_provider_options(text: str) -> dict:
    """The options of a ``wsrep_provider_options`` value. Unlike upstream,
    empty parts (a trailing ``;``) are skipped.

    Args:
        text (str): The value.

    Raises:
        DbaError: It is empty, or a part has no ``=``.
    """
    text = trim_space(text)
    if not text:
        raise DbaError("The provider options are empty.")
    options = {}
    for part in text.split(_PROVIDER_OPTIONS_DELIMITER):
        if trim_space(part):
            key, value, _quoted = parse_option_line(part)
            options[key] = value
    return options


def _safe(value, what: str) -> str:
    if not isinstance(value, str) or not value or _UNSAFE.search(value):
        raise DbaError(f"{what} is a non-empty text without double quotes, backslashes or line breaks.")
    return value


def _tls_files(tls: str, tls_files) -> dict:
    if tls not in cat.TLS_MODES:
        raise DbaError(f"`tls` is one of {', '.join(cat.TLS_MODES)}, not {tls!r}.")
    if tls == "off":
        return {}
    files = dict(tls_files or {})
    files.setdefault("client_cert", files.get("cert"))
    files.setdefault("client_key", files.get("key"))
    for name in ("ca", "cert", "key", "client_cert", "client_key"):
        path = files.get(name)
        if not isinstance(path, str) or not path.startswith("/") or _UNSAFE.search(path) or ";" in path:
            raise DbaError(f"With TLS `{tls}`, `tls_files.{name}` is the absolute path of the node's file.")
    return files


def _socket_options(tls: str, files: dict) -> dict:
    if tls == "off":
        return {OPT_SOCKET_SSL: "false"}
    return {OPT_SOCKET_SSL: "true", OPT_SOCKET_SSL_CA: files["ca"], OPT_SOCKET_SSL_CERT: files["cert"],
            OPT_SOCKET_SSL_KEY: files["key"],
            # Plain connections are still accepted unless TLS is required.
            OPT_SOCKET_DYNAMIC: "false" if tls == "required" else "true"}


def arbiter_options(node_address: str, tls: str = "off", tls_files: Optional[dict] = None) -> str:
    """The provider options of an arbitrator (``garbd --options``): where it
    listens for the members, and the cluster's TLS as the members have it.

    Raises:
        DbaError: The address or the TLS files are not valid.
    """
    options = {OPT_GMCAST_LISTEN_ADDRESS: _gmcast_listen_address(node_address),
               **_socket_options(tls, _tls_files(tls, tls_files))}
    return provider_options_text(options)


# operator: pkg/galera/config/config.go ConfigFile.getProviderOptions
def _provider_options(node_address: str, tls: str, files: dict, extra) -> str:
    options = {OPT_GMCAST_LISTEN_ADDRESS: _gmcast_listen_address(node_address),
               OPT_IST_RECEIVE_ADDRESS: _ist_receive_address(node_address), **_socket_options(tls, files)}
    for key, value in (extra or {}).items():
        if key in ENGINE_PROVIDER_OPTIONS:
            raise DbaError(f"The provider option `{key}` is set by the engine.")
        if not _NAME.fullmatch(str(key)) or ";" in _safe(value, f"The provider option `{key}`"):
            raise DbaError(f"The provider option {key!r} is not a valid name and value.")
        options[key] = value
    return provider_options_text(options)


# operator: pkg/galera/config/config.go ConfigFile.clusterAddress
def cluster_address(addresses) -> str:
    """``wsrep_cluster_address``: ``gcomm://`` and the members' addresses,
    IPv6 ones in brackets.

    Args:
        addresses: The members' host names or addresses, garbd's included.

    Raises:
        DbaError: There is none, or one is not a host name or address.
    """
    if not addresses:
        raise DbaError("A Galera cluster address needs at least one member.")
    hosts = []
    for address in addresses:
        try:
            hosts.append(_wrapped(address))
        except DbaError:
            if not isinstance(address, str) or not _NAME.fullmatch(address):
                raise DbaError(f"{address!r} is no host name or address of a member.") from None
            hosts.append(address)
    return f"gcomm://{','.join(hosts)}"


# operator: pkg/galera/config/config.go ConfigFile.Marshal
def config_file(*, cluster_name: str, members, node_name: str, node_address: str, provider: str,
                replica_threads: int = 1, sst_method: str = SST_MARIABACKUP, sst_user: Optional[str] = None,
                sst_password: str = "", provider_options: Optional[dict] = None, tls: str = "off",
                tls_files: Optional[dict] = None, encrypt_sst: bool = True, bind_address: Optional[str] = "*") -> str:
    """The Galera configuration of one node, as an option file.

    Args:
        cluster_name (str): ``wsrep_cluster_name``, the same on every
            member; letters, digits, ``.``, ``_`` and ``-``.
        members: The host names or addresses of the set's members, this node
            and garbd's included (:func:`cluster_address`).
        node_name (str): The node's name.
        node_address (str): The node's private IP address, where it listens
            for its peers.
        provider (str): The provider library on the node (:func:`provider_path`).
        replica_threads (int): ``wsrep_slave_threads``, at least 1.
        sst_method (str): One of :data:`SST_METHODS`.
        sst_user (str): The account a ``mariabackup`` transfer reads the
            donor with; without one, the line is left out and the transfer
            connects as the server's operating system user (``unix_socket``).
        sst_password (str): Its password; empty for ``unix_socket``.
        provider_options (dict): More provider options, by name; not those of
            :data:`ENGINE_PROVIDER_OPTIONS`.
        tls (str): The set's TLS setting, one of ``off``, ``on`` (encrypted,
            plain connections still accepted) and ``required``.
        tls_files (dict): With TLS, the absolute paths on the node of ``ca``
            (the deployment's authority), ``cert`` and ``key`` (the node's),
            and optionally ``client_cert`` and ``client_key`` for the state
            transfer's side (``cert`` and ``key`` without them).
        encrypt_sst (bool): With TLS, whether the state transfer is
            encrypted too (the ``[sst]`` group).
        bind_address (str): ``bind_address``; upstream's ``*`` by default.
            None leaves the line out, for an engine that writes where the
            server listens itself (:func:`.server.config_file`).

    Returns:
        The file's content, ending in a line break.

    Raises:
        DbaError: A value is not valid.
    """
    if not isinstance(cluster_name, str) or not _NAME.fullmatch(cluster_name):
        raise DbaError(f"{cluster_name!r} is no Galera cluster name: letters, digits, `.`, `_` and `-`.")
    _ip(node_address)
    if not is_int(replica_threads) or replica_threads < 1:
        raise DbaError("`replica_threads` is a whole number of at least 1.")
    if sst_method not in SST_METHODS:
        raise DbaError(f"The state transfer method is one of {', '.join(SST_METHODS)}, not {sst_method!r}.")
    if not isinstance(provider, str) or not _PATH.fullmatch(provider):
        raise DbaError(f"The provider is the absolute path of the library on the node, not {provider!r}.")
    files = _tls_files(tls, tls_files)
    bind = [f"bind_address={_safe(bind_address, 'The bind address')}"] if bind_address else []
    lines = [
        "[mariadb]",
        *bind,
        "default_storage_engine=InnoDB",
        "binlog_format=row",
        "innodb_autoinc_lock_mode=2",
        "",
        "# Cluster",
        "wsrep_on=ON",
        option_line("wsrep_cluster_address", cluster_address(members), True),
        f"wsrep_cluster_name={cluster_name}",
        f"wsrep_slave_threads={replica_threads}",
        "",
        "# Node",
        option_line(NODE_ADDRESS_KEY, node_address, True),
        option_line("wsrep_node_name", _safe(node_name, "The node name"), True),
        "",
        "# Provider",
        f"wsrep_provider={provider}",
        option_line(PROVIDER_OPTIONS_KEY, _provider_options(node_address, tls, files, provider_options), True),
        "",
        "# SST",
        option_line("wsrep_sst_method", sst_method, True),
    ]
    if sst_method == SST_MARIABACKUP and sst_user is not None:
        password = _safe(sst_password, "The state transfer password") if sst_password else ""
        lines.append(option_line("wsrep_sst_auth", f"{_safe(sst_user, 'The state transfer user')}:{password}",
                                 True))
    lines.append(option_line(SST_RECEIVE_ADDRESS_KEY, _sst_receive_address(node_address), True))
    if files and encrypt_sst:
        lines += ["[sst]", "encrypt=3", f"tca={files['ca']}", f"tcert={files['client_cert']}",
                  f"tkey={files['client_key']}"]
    return "\n".join(lines) + "\n"


# operator: pkg/galera/config/config.go getUpdatedConfigLine
def _updated_line(line: str, node_address: str) -> str:
    if line.startswith(NODE_ADDRESS_KEY):
        return option_line(NODE_ADDRESS_KEY, node_address, True)
    if line.startswith(SST_RECEIVE_ADDRESS_KEY):
        return option_line(SST_RECEIVE_ADDRESS_KEY, _sst_receive_address(node_address), True)
    if line.startswith(PROVIDER_OPTIONS_KEY):
        _key, value, _quoted = parse_option_line(line)
        options = parse_provider_options(value)
        options.update({OPT_GMCAST_LISTEN_ADDRESS: _gmcast_listen_address(node_address),
                        OPT_IST_RECEIVE_ADDRESS: _ist_receive_address(node_address)})
        return option_line(PROVIDER_OPTIONS_KEY, provider_options_text(options), True)
    return line


# operator: pkg/galera/config/config.go UpdateConfig
def update_config(config: str, node_address: str) -> str:
    """A node's Galera configuration moved to a new address: the node
    address, the state transfer's receive address and the provider's listen
    and receive addresses; every other line as it was.

    Args:
        config (str): The configuration, as :func:`config_file` wrote it.
        node_address (str): The node's new private IP address.

    Raises:
        DbaError: The address is no IP address, or the provider options
            cannot be read.
    """
    _ip(node_address)
    return "\n".join(_updated_line(line, node_address) for line in scan_lines(config))
