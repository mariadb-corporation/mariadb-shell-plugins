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

"""The dba functions of the shell.

They store and use the GUI API keys - those of the MariaDB VS Code
extension and of the user at the shell. The MCP keys are mcp setup's (see
dba_plugin.dba_core.lib.api_keys).
"""

# cSpell:ignore mysqlsh MariaDB

from mysqlsh.plugin_manager import plugin_function

from dba_plugin.dba_core.lib import deployments, operations, s3_targets
from dba_plugin.dba_core.lib.objects import plain, shell_call, task_answer
from dba_plugin.dba_core.lib.packages import service as packages


@plugin_function("dba.list.vendors", shell=True, cli=True, web=True)
def list_vendors(feature_set: str = None) -> list:
    """Lists the cloud vendors, optionally only those with a feature set.

    Args:
        feature_set (str): Only the vendors implementing this feature set,
            ManagedService or CoreCompute.

    Returns:
        One dict per vendor with its name, display_name, feature_sets,
        object_types, api_key_projects (the projects an API key is
        stored for), supports_organization and needs_endpoint; a vendor
        that supports organizations also has api_key_organizations, the
        organization stored with each project's key that has one, and a
        vendor that needs an endpoint api_key_endpoints, the API URL stored
        with each project's key.
    """
    return shell_call(lambda: operations.list_vendors(feature_set))


@plugin_function("dba.set.apiKey", shell=True, cli=False, web=True)
def set_api_key(
    vendor_name: str, key: str, project: str = None, organization: str = None,
    endpoint: str = None, tls_ca_certificate: str = None, tls_fingerprint: str = None,
    address_range: str = None,
) -> dict:
    """Stores the REST API key of a vendor in the shell's secret store.

    The key is stored as GUI:DBA_API_KEY:<vendor>:<project>, replacing the
    one stored before, and the organization as
    GUI:DBA_ORGANIZATION:<vendor>:<project>. The keys an MCP server uses
    for agents are stored with mcp setup instead.

    Args:
        vendor_name (str): The vendor, e.g. hetzner.
        key (str): The API key.
        project (str): The project the key is for. Defaults to default.
        organization (str): The id of the vendor's organization the key
            works in, for a key that reaches several (MariaDB Cloud's
            X-MDB-Org). Omitted, the key works in its default organization
            and an organization stored before is deleted.
        endpoint (str): The URL of the API of a vendor on your own machines
            (needs_endpoint in dba.list.vendors), such as
            https://192.0.2.10:8006 for Proxmox VE. Stored with the key as
            GUI:DBA_ENDPOINT:<vendor>:<project>.
        tls_ca_certificate (str): With endpoint: the PEM certificate of the
            CA the API's certificate is signed by, such as a Proxmox
            cluster's /etc/pve/pve-root-ca.pem.
        tls_fingerprint (str): With endpoint, instead: the SHA-256
            fingerprint of the API's own certificate, which is pinned.
            Without either, the system's CAs are trusted.
        address_range (str): With endpoint: the fixed IPv4 addresses the
            servers it creates may get, such as 192.0.2.230-239, reserved
            for them on your network (outside its DHCP range). Without one,
            servers get their addresses by DHCP.

    Returns:
        The vendor, project and secret store key, the organization and
        endpoint if one was stored, and what the vendor's API said of the
        key where it checks keys. Never the API key.
    """
    return shell_call(
        lambda: operations.set_api_key(
            vendor_name, key, project, organization=organization, endpoint=endpoint,
            tls_ca_certificate=tls_ca_certificate, tls_fingerprint=tls_fingerprint,
            address_range=address_range,
        )
    )


@plugin_function("dba.set.s3Target", shell=True, cli=False, web=True)
def set_s3_target(
    name: str, bucket: str, access_key_id: str, secret_access_key: str, region: str = None,
    endpoint: str = None,
) -> dict:
    """Stores an S3 target the backup action dumps to in the shell's secret store.

    The target is stored as GUI:DBA_S3_TARGET:<name>, replacing the one
    stored before. The targets an MCP server's agents use are stored with
    mcp setup instead.

    Args:
        name (str): The target's name, which a backup names. Defaults to default.
        bucket (str): The bucket, which must exist.
        access_key_id (str): The access key id that writes to it.
        secret_access_key (str): Its secret access key.
        region (str): The bucket's region. Defaults to us-east-1.
        endpoint (str): The URL of an S3 service other than AWS, such as
            https://s3.example.com:9000.

    Returns:
        The name, bucket, region, endpoint and access key id. Never the
        secret access key.
    """
    return shell_call(lambda: s3_targets.store_target(name, bucket, access_key_id, secret_access_key, region,
                                                      endpoint))


@plugin_function("dba.list.s3Targets", shell=True, cli=True, web=True)
def list_s3_targets() -> list:
    """Lists the S3 targets the backup action can dump to.

    Returns:
        One dict per target: name, bucket, region, endpoint and access key
        id. Never a secret access key.
    """
    return shell_call(lambda: s3_targets.list_targets())


@plugin_function("dba.delete.s3Target", shell=True, cli=True, web=True)
def delete_s3_target(name: str = None) -> bool:
    """Deletes a stored S3 target.

    Args:
        name (str): The target. Defaults to default.

    Returns:
        Whether one was stored.
    """
    return shell_call(lambda: s3_targets.delete_target(name))


@plugin_function("dba.set.packageRepository", shell=True, cli=True, web=True)
def set_package_repository(
    location: str = None, downloads: bool = True, require_checksums: bool = False,
) -> dict:
    """Sets the package repository the topology manager installs from.

    The setting is this machine's. A location is a folder, such as a mounted
    share, or s3://TARGET/PREFIX with the name of an S3 target stored with
    dba.set.s3Target. An empty folder or prefix becomes a repository.

    Args:
        location (str): The folder or S3 location. Omitted, a folder of your
            own, which fills itself with what is downloaded.
        downloads (bool): Whether a package the repository lacks may be
            downloaded. With false, only what it holds can be deployed.
        require_checksums (bool): Whether a package without a checksum file
            is refused.

    Returns:
        The location, downloads and require_checksums.
    """
    return shell_call(lambda: packages.set_repository(location, downloads, require_checksums))


@plugin_function("dba.get.packages", shell=True, cli=True, web=True)
def get_packages(
    detail: str = None, product: str = None, version: str = None, platform: str = None, topology_path: str = None,
) -> dict:
    """Returns what the package repository holds.

    Args:
        detail (str): packages, the default; package_updates, the newer
            releases published of what it holds; or products, those a
            repository can hold.
        product (str): Only this product, such as mariadb-server.
        version (str): Only this version, or this series, such as 11.8.
        platform (str): Only this platform, such as linux-x64.
        topology_path (str): A topology project file, to list what its
            deployment needs too.

    Returns:
        The repository's settings and its packages with their size and
        findings, the updates, or the products.
    """
    return shell_call(lambda: packages.get_packages(
        detail, product, version, platform, deployments.topology_document(topology_path)))


@plugin_function("dba.change.packages", shell=True, cli=True, web=True)
def change_packages(action: str, options: dict = None, topology_path: str = None) -> dict:
    """Starts a task changing or checking the package repository.

    Args:
        action (str): fetch, add, copy, verify or remove.
        options (dict): The action's options.
        topology_path (str): For fetch and copy, a topology project file
            instead of a product: the packages its deployment needs.

    The options are:
        - product: the product, such as mariadb-server.
        - version: the full version, or for fetch, copy and verify a series.
        - platforms: a list of platforms; for add, platform names the one.
        - files: for add, the list of the packages' paths.
        - to: for copy, the folder or s3://TARGET/PREFIX to copy to.
        - replace: for add and copy, true replaces other content under the
          same version.
        - write_checksums: for verify, true writes a checksum file for each
          package that has none.
        - dry_run: for fetch and copy, true only says what would be done.

    Returns:
        The task's id and status; on the command line the task's result.
    """
    return task_answer(shell_call(lambda: packages.change_packages(
        f"{action}_packages", plain(options), deployments.topology_document(topology_path))), "dba.change.packages")


@plugin_function("dba.list.vendor.objectSupport", shell=True, cli=True, web=True)
def list_object_support(vendor_name: str = None) -> list:
    """Lists the standardized object types the dba plugin supports.

    Without a vendor, every object type with its description, feature set,
    settings to create objects with and the vendors supporting it. With one, the types
    that vendor supports and the operations it supports on each.

    Args:
        vendor_name (str): The vendor.

    Returns:
        One dict per object type.
    """
    return shell_call(lambda: operations.object_support(vendor_name))


@plugin_function("dba.get.vendor.objectInfo", shell=True, cli=True, web=True)
def get_object_info(vendor_name: str, object_type: str, project: str = None) -> dict:
    """Returns what of an object type a vendor offers to create.

    For VMs the sizes (architecture, cores, RAM, disk, included traffic
    and prices where the vendor reports them), locations and images; for a
    managed MariaDB service its sizes, versions and regions; for the other
    types what applies to them.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        project (str): The project whose API key to use.

    Returns:
        A dict of lists.
    """
    return shell_call(lambda: operations.object_info(vendor_name, object_type, project))


@plugin_function("dba.get.vendor.objectSettingsInfo", shell=True, cli=True, web=True)
def get_object_settings_info(vendor_name: str, object_type: str, project: str = None) -> dict:
    """Returns the settings to create an object type with, described for a dialog.

    Every setting the vendor takes for the type, the standardized ones it
    supports and its own, with what a dialog needs to show and check it.
    That is its position, section, caption, description, type, whether it
    is required, its default, range and form, and whether it can be
    changed once the object is deployed. Where there is a choice, the
    values to choose from come with it, with how to show them and which
    apply with the other settings chosen. These are what the vendor offers,
    such as sizes with their resources and prices, locations and images,
    and what is deployed, such as networks, SSH keys and VMs.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        project (str): The project whose API key to use.

    Returns:
        A dict: vendor, display_name, object_type, groups (the sections,
        in order) and settings (each setting by its key, in order). See the
        dba plugin's README for every attribute of a setting.
    """
    return shell_call(lambda: operations.settings_info(vendor_name, object_type, project))


@plugin_function("dba.validate.vendor.objectSettings", shell=True, cli=True, web=True)
def validate_object_settings(
    vendor_name: str, object_type: str, settings: dict, project: str = None, object_name: str = None
) -> dict:
    """Checks the settings to create an object with, before it is created.

    Checks what dba.create.vendor.object checks before it starts its task,
    which is the settings required and supported, the type, range and form
    of each value and the vendor's own rules. Then it checks them against
    the vendor, that the sizes, locations, images and versions named are
    offered, together, and that the objects named are deployed. Nothing is
    created.

    With an object name, it checks the settings to change that object with
    instead, as dba.update.vendor.object does.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        settings (dict): The settings, as dba.create.vendor.object takes them,
            or only those to change, as dba.update.vendor.object does.
        project (str): The project to create it in, or that the object is in.
        object_name (str): The name or id of the object to change.

    Returns:
        A dict: valid, errors and warnings. Each problem has a message and
        the keys of the settings it is about.
    """
    return shell_call(
        lambda: operations.validate_settings(
            vendor_name, object_type, plain(settings), project, object_name=object_name
        )
    )


@plugin_function("dba.get.vendor.objectStatus", shell=True, cli=True, web=True)
def get_object_status(
    vendor_name: str, object_type: str, object_name: str, project: str = None
) -> dict:
    """Returns the current status of one deployed vendor object.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        object_name (str): The object's name or id.
        project (str): The project it belongs to.

    Returns:
        The object, with its current status.
    """
    return shell_call(
        lambda: operations.object_status(vendor_name, object_type, object_name, project)
    )


@plugin_function("dba.list.vendor.objects", shell=True, cli=True, web=True)
def list_objects(
    vendor_name: str, object_type: str, tags=None, project: str = None
) -> list:
    """Lists the deployed objects of a type at a vendor.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        tags: Only objects with these tags: a dict, a list of key=value
            strings or a comma-separated string of them. A key without a
            value matches any value.
        project (str): The project to list.

    Returns:
        One dict per object: object_type, id, name, status, location,
        labels, created, vendor_type and properties.
    """
    return shell_call(
        lambda: operations.list_objects(vendor_name, object_type, plain(tags), project)
    )


@plugin_function("dba.create.vendor.object", shell=True, cli=True, web=True)
def create_object(
    vendor_name: str, object_type: str, settings: dict, project: str = None
) -> dict:
    """Starts creating a vendor object, such as a VM, as a background task.

    The settings of each object type are listed by
    dba.list.vendor.objectSupport(). Every type takes name, labels and
    vendor_settings, a dict merged into the vendor's own request as is.

    Creating takes minutes, a managed service far longer, so this returns
    the id of a task at once. Follow it with task.get(taskId), which reports
    the vendor's status of the object as it changes. The task ends once the
    object is ready to use, with the object as its result. Cancelling it
    with task.cancel(taskId) stops the waiting, not the vendor; delete what
    was created on its own.

    On the command line, mariadb-shell -- dba create vendor object ...,
    the call waits for the task instead. It writes the vendor's statuses
    to stderr as they come and returns the object once it is ready, or
    fails with the task's error. Ctrl+C cancels the task.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        settings (dict): The object's settings.
        project (str): The project to create it in.

    Returns:
        The task_id and status of the task; on the command line, the object.
    """
    return shell_call(
        lambda: task_answer(
            operations.create_object(vendor_name, object_type, plain(settings), project),
            "dba.create.vendor.object",
        )
    )


@plugin_function("dba.update.vendor.object", shell=True, cli=True, web=True)
def update_object(
    vendor_name: str, object_type: str, object_name: str, settings: dict, project: str = None
) -> dict:
    """Starts changing a vendor object, such as a VM, as a background task.

    Takes only the settings to change, with their new values. Which
    settings can change is what dba.get.vendor.objectSettingsInfo() marks
    is_updatable. New labels replace the object's labels.

    This returns the id of a task at once. Follow it with task.get(taskId).
    The task ends once the object is ready again, with the object as its
    result.

    On the command line, mariadb-shell -- dba update vendor object ...,
    the call waits for the task instead and returns the object, or fails
    with the task's error. Ctrl+C cancels the task.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        object_name (str): The object's name or id.
        settings (dict): The settings to change.
        project (str): The project it belongs to.

    Returns:
        The task_id and status of the task; on the command line, the object.
    """
    return shell_call(
        lambda: task_answer(
            operations.update_object(vendor_name, object_type, object_name, plain(settings), project),
            "dba.update.vendor.object",
        )
    )


@plugin_function("dba.delete.vendor.object", shell=True, cli=True, web=True)
def delete_object(
    vendor_name: str, object_type: str, object_name: str, project: str = None
) -> dict:
    """Starts deleting a vendor object, such as a VM, as a background task.

    Returns the id of a task at once. Follow it with task.get(taskId). The
    task ends once the vendor no longer lists the object, with the object as
    it was and what the vendor reported as its result. Deleting a VM keeps
    the volumes attached to it. On the command line, the call waits for the
    task and returns its result.

    Args:
        vendor_name (str): The vendor.
        object_type (str): The standardized object type, e.g. vms.
        object_name (str): The object's name or id.
        project (str): The project it belongs to.

    Returns:
        The task_id and status of the task; on the command line, the object
        deleted and what the vendor reported.
    """
    return shell_call(
        lambda: task_answer(
            operations.delete_object(vendor_name, object_type, object_name, project),
            "dba.delete.vendor.object",
        )
    )


# --- Topologies and their deployments -----------------------------------------------
# (dba_plugin/docs/topology-manager-contract.md, sections 4 to 8)


@plugin_function("dba.get.topology", shell=True, cli=True, web=True)
def get_topology(topology_path: str = None, detail: str = None) -> dict:
    """Returns a topology project file with its validation, or the options a topology is built from.

    Args:
        topology_path (str): The project file, <name>.topology.json; not
            needed for the options.
        detail (str): document (the default): the file, its hash, its
            validation findings and per target whether it can be deployed;
            or options: the kinds, components, package sources, vendors,
            actions and edits to choose from.

    Returns:
        The answer of the detail asked for.
    """
    return shell_call(lambda: deployments.get_topology(topology_path, detail))


@plugin_function("dba.edit.topology", shell=True, cli=True, web=True)
def edit_topology(
    action: str,
    topology_path: str,
    name: str = None,
    kind: str = None,
    nodes: int = None,
    version: str = None,
    edits: list = None,
    document: dict = None,
    base_hash: str = None,
    dry_run: bool = False,
) -> dict:
    """Creates a topology project file, or changes one.

    create writes a new file with one database set, one group of database
    nodes and a target on the local container engine. edit applies a list
    of edits, in order and all or nothing; set replaces the whole document.
    A change is made against the hash dba.get.topology gave, so that two
    writers cannot overwrite each other.

    Args:
        action (str): create, edit or set.
        topology_path (str): The project file; for create also the folder
            to create it in.
        name (str): create: the topology's name.
        kind (str): create: the set's kind, galera (the default) or async.
        nodes (int): create: the number of database nodes, 3 by default.
        version (str): create: the server series, such as 11.8, or an
            exact version; the newest series published for Linux by default.
        edits (list): edit: the edits; dba.get.topology's options list them.
        document (dict): set: the whole document.
        base_hash (str): edit and set: the hash the change was made
            against; needed when the file exists.
        dry_run (bool): Answer what would be written, and write nothing.

    Returns:
        What dba.get.topology answers for the new document, with
        changed_targets (the targets whose design revision moved) and
        written.
    """
    return shell_call(
        lambda: deployments.edit_topology(
            action, topology_path, name=name, kind=kind, nodes=nodes, version=version,
            edits=plain(edits), document=plain(document), base_hash=base_hash, dry_run=dry_run,
        )
    )


@plugin_function("dba.get.deployment", shell=True, cli=True, web=True)
def get_deployment(
    topology_path: str = None,
    target: str = None,
    deployment_id: str = None,
    vendor: str = None,
    project: str = None,
    detail: str = None,
    component: str = None,
    lines: int = None,
    limit: int = None,
    before: str = None,
) -> dict:
    """Returns a deployment's status, plan, resources, history or logs, or lists this machine's deployments.

    Args:
        topology_path (str): The project file, with target.
        target (str): The target whose deployment is meant.
        deployment_id (str): Or the deployment's id.
        vendor (str): With project: where to look for a deployment by id.
        project (str): The vendor project.
        detail (str): status (the default), plan, resources, history or
            logs.
        component (str): logs: the component instance id, such as
            shop-test-db-1/mariadb.
        lines (int): logs: how many lines, 200 by default.
        limit (int): history: how many records, 50 by default.
        before (str): history: only records older than this one.

    Returns:
        The answer of the detail asked for; without a deployment named, the
        list of this machine's deployments.
    """
    return shell_call(
        lambda: deployments.get_deployment(
            topology_path, target, deployment_id, vendor=vendor, project=project, detail=detail,
            component=component, lines=lines, limit=limit, before=before,
        )
    )


@plugin_function("dba.change.deployment", shell=True, cli=True, web=True)
def change_deployment(
    action: str,
    topology_path: str = None,
    target: str = None,
    deployment_id: str = None,
    set: str = None,  # noqa: A002 - the contract's name, setName nowhere else
    node: str = None,
    component: str = None,
    options: dict = None,
    confirm: str = None,
) -> dict:
    """Starts an action on a deployment, one of its database sets, a node or a component, as a background task.

    The actions, with their scopes and options, are listed by
    dba.get.topology(detail="options").

    Args:
        action (str): The action, such as deploy, switchover or restart.
        topology_path (str): The project file, with target.
        target (str): The target whose deployment is meant.
        deployment_id (str): Or the deployment's id; not for deploy and
            upgrade, which work from the file.
        set (str): The database set; may be left out while there is one.
        node (str): The node, such as shop-test-db-2.
        component (str): The component instance id, such as
            shop-test-db-2/mariadb.
        options (dict): The action's options.
        confirm (str): For a forced choice, and for rebuild: the name of the
            node chosen.

    Returns:
        The task_id and status of the task.
    """
    return shell_call(
        lambda: deployments.change_deployment(
            action, topology_path, target, deployment_id, set_name=set, node=node,
            component=component, options=plain(options), confirm=confirm,
        )
    )


@plugin_function("dba.delete.deployment", shell=True, cli=True, web=True)
def delete_deployment(
    topology_path: str = None,
    target: str = None,
    deployment_id: str = None,
    confirm: str = None,
    confirm_project: str = None,
    delete_data: bool = False,
    confirm_delete_data: str = None,
) -> dict:
    """Starts deleting a deployment and everything carrying its label at the vendor, as a background task.

    The data volumes are kept unless delete_data is given, so that a later
    deploy of the same target reuses them.

    Args:
        topology_path (str): The project file, with target.
        target (str): The target whose deployment is meant.
        deployment_id (str): Or the deployment's id.
        confirm (str): The deployment's name, <topology>/<target>.
        confirm_project (str): On a cloud vendor: the vendor project.
        delete_data (bool): Also delete the data volumes.
        confirm_delete_data (str): With delete_data: the deployment's name
            again.

    Returns:
        The task_id and status of the task.
    """
    return shell_call(
        lambda: deployments.delete_deployment(
            topology_path, target, deployment_id, confirm=confirm, confirm_project=confirm_project,
            delete_data=delete_data, confirm_delete_data=confirm_delete_data,
        )
    )
