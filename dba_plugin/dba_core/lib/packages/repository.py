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

"""A package repository: listing, finding, adding and checking packages.

What there is follows from the files' paths (:mod:`.layout`); where they are
is the storage's business (:mod:`.storage`, :mod:`.s3`).
"""

# cSpell:ignore MariaDB

import hashlib
import os
import tempfile
from typing import Optional

from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout
from dba_plugin.dba_core.lib.packages.layout import Unit


def file_sha256(path: str) -> str:
    """The SHA-256 of a file, read in blocks."""
    digest = hashlib.sha256()
    with open(path, "rb") as package_file:
        for block in iter(lambda: package_file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _quiet(line) -> None:
    pass


class Repository:
    """See the module's docstring.

    Args:
        storage: Where the files are.
        cache (Repository): This machine's own repository, which keeps what
            is used of one that is elsewhere; None for a folder.
    """

    def __init__(self, storage, cache: Optional["Repository"] = None):
        self.storage = storage
        self.cache = cache
        self._computed = {}

    @property
    def location(self) -> str:
        return self.storage.location

    def read(self) -> tuple:
        """The units and the findings on names that are not the layout's."""
        return layout.read(self.storage.files())

    def units(self, product: Optional[str] = None, version: Optional[str] = None,
              platform: Optional[str] = None) -> list:
        """The units, sorted by product, version and platform."""
        return [u for u in self.read()[0] if product in (None, u.product) and version in (None, u.version)
                and platform in (None, u.platform)]

    def find(self, product: str, version: str, platform: str) -> Optional[Unit]:
        """The unit of a version for a platform, or for any; None where
        there is none that is complete."""
        for wanted in (platform, layout.ANY_PLATFORM):
            for unit in self.units(product, version, wanted):
                if unit.usable:
                    return unit
        return None

    def versions(self, product: str) -> dict:
        """The platforms of each version of a product that has a complete unit."""
        found = {}
        for unit in self.units(product):
            if unit.usable:
                found.setdefault(unit.version, set()).add(unit.platform)
        return found

    def recorded_checksum(self, unit: Unit, name: str) -> Optional[str]:
        """What a package's ``.sha256`` file gives; None without the file.

        Raises:
            DbaError: The file is there and holds no checksum of the package.
        """
        if name not in unit.checksums:
            return None
        path = f"{unit.path}/{name}{layout.CHECKSUM_SUFFIX}"
        found = layout.parse_checksum(self.storage.read(path), name)
        if found is None:
            raise DbaError(f"{path} of the package repository {self.location} holds no SHA-256 of `{name}`.")
        return found

    def checksum(self, unit: Unit, name: str) -> str:
        """A package's SHA-256: the recorded one, else that of its content."""
        recorded = self.recorded_checksum(unit, name)
        if recorded is not None:
            return recorded
        path = self.storage.local(f"{unit.path}/{name}")
        if path is None:
            path = self.file(unit, name)
        state = os.stat(path)
        key = (path, state.st_size, state.st_mtime_ns)
        if key not in self._computed:
            self._computed[key] = file_sha256(path)
        return self._computed[key]

    def file(self, unit: Unit, name: str, log=_quiet) -> str:
        """A package as a file on this machine, its checksum checked where
        one is recorded.

        Raises:
            DbaError: It does not match its checksum, or cannot be read.
        """
        expected = self.recorded_checksum(unit, name)
        path = self.storage.local(f"{unit.path}/{name}")
        if path is not None:
            if expected is not None:
                self._check(unit, name, path, expected)
            return path
        return self._cached(unit, name, expected, log)

    def _check(self, unit: Unit, name: str, path: str, expected: str) -> None:
        try:
            actual = file_sha256(path)
        except OSError as e:
            raise DbaError(f"{unit.path}/{name} of the package repository {self.location} cannot be read: {e}") from e
        if actual != expected:
            raise DbaError(f"{unit.path}/{name} of the package repository {self.location} does not match its checksum "
                           f"(expected {expected}, got {actual}): it is damaged or was changed.")

    def _cached(self, unit: Unit, name: str, expected: Optional[str], log) -> str:
        """A package of a repository elsewhere, kept in this machine's own."""
        kept = self.cache.find(unit.product, unit.version, unit.platform)
        if kept is not None and expected is not None and kept.package == name \
                and self.cache.recorded_checksum(kept, name) == expected:
            try:
                return self.cache.file(kept, name)
            except DbaError:
                pass  # damaged since: fetched again
        log(f"copying {name} from {self.location}")
        with tempfile.TemporaryDirectory(prefix="dba-package-") as folder:
            path = os.path.join(folder, name)
            self.storage.download(f"{unit.path}/{name}", path)
            if expected is not None:
                self._check(unit, name, path, expected)
            self.cache.add(unit.product, unit.version, unit.platform, [path], replace=True)
        return self.cache.storage.local(f"{unit.path}/{name}")

    def add(self, product: str, version: str, platform: str, paths, *, replace: bool = False,
            checksums: Optional[dict] = None, log=_quiet) -> Unit:
        """Adds a unit from local files.

        Args:
            product (str): The product.
            version (str): The full version.
            platform (str): The platform.
            paths: The packages' files.
            replace (bool): Whether to replace other content under the
                same version and platform.
            checksums (dict): The SHA-256 by file name where the caller
                just checked it.
            log: Called with each line worth reporting.

        Returns:
            Unit: The unit; the one there was where it holds the same.

        Raises:
            DbaError: A name is not the layout's, a file is not the
                product's, or other content is there already.
        """
        path = layout.unit_path(product, version, platform)
        files = {}
        for source in paths:
            name = layout.check_file_name(os.path.basename(str(source)))
            if not os.path.isfile(source):
                raise DbaError(f"There is no file {source}.")
            if name in files:
                raise DbaError(f"`{name}` is given twice.")
            files[name] = str(source)
        content = {f"{path}/{name}": 0 for name in files}
        content.update({f"{path}/{name}{layout.CHECKSUM_SUFFIX}": 0 for name in files})
        units, _ = layout.read(content)
        if not units or not units[0].usable:
            known = layout.PRODUCTS[product]
            raise DbaError(f"{known.title} takes {'one package' if known.single else 'packages'} named like "
                           f"`{known.package}`, and {', '.join(files) or 'no file'} was given.")
        sums = {name: (checksums or {}).get(name) or file_sha256(source) for name, source in files.items()}
        there = next(iter(self.units(product, version, platform)), None)
        if not replace and there is not None and there.usable and set(there.files) == set(files) \
                and all(there.files[name] == os.path.getsize(files[name]) for name in files) \
                and all(self.checksum(there, name) == sums[name] for name in files):
            for name in set(files) - there.checksums:
                self.storage.put(f"{path}/{name}{layout.CHECKSUM_SUFFIX}", layout.checksum_text(sums[name], name))
            return self.units(product, version, platform)[0]
        log(f"adding {path} to {self.location}")
        self.storage.put_unit(path, files, sums, replace=replace)
        return self.units(product, version, platform)[0]

    def verify(self, units, *, write_missing: bool = False, log=_quiet) -> list:
        """Checks the content of packages against their checksums.

        Args:
            units: The units to check.
            write_missing (bool): Whether to write a checksum file for a
                package that has none, from the content it has now.
            log: Called with each line worth reporting.

        Returns:
            list: One ``{path, state}`` per package: ``ok``, ``damaged``,
            ``no_checksum`` or ``checksum_written``.
        """
        found = []
        for unit in units:
            for name in sorted(unit.files):
                path = f"{unit.path}/{name}"
                log(f"checking {path}")
                actual = self._content_checksum(path)
                if name in unit.checksums:
                    recorded = layout.parse_checksum(self.storage.read(path + layout.CHECKSUM_SUFFIX), name)
                    state = "ok" if recorded == actual else "damaged"
                elif write_missing:
                    self.storage.put(path + layout.CHECKSUM_SUFFIX, layout.checksum_text(actual, name))
                    state = "checksum_written"
                else:
                    state = layout.NO_CHECKSUM
                found.append({"path": path, "state": state})
        return found

    def remove(self, unit: Unit) -> None:
        """Deletes a unit."""
        self.storage.remove_unit(unit.path)

    def copy_to(self, unit: Unit, target: "Repository", replace: bool = False, log=_quiet) -> str:
        """Copies a unit into another repository, its checksums checked.

        Returns:
            str: ``copied``; ``present`` where the target holds the same, or
            ``different`` where it holds other content and not ``replace``.

        Raises:
            DbaError: A package is damaged, or cannot be read or written.
        """
        with tempfile.TemporaryDirectory(prefix="dba-package-") as folder:
            there = next(iter(target.units(unit.product, unit.version, unit.platform)), None)
            same_files = there is not None and there.usable and there.files == unit.files
            recorded = {name: self.recorded_checksum(unit, name) for name in unit.files}
            if same_files and all(recorded[name] and target.recorded_checksum(there, name) == recorded[name]
                                  for name in unit.files):
                return "present"
            if there is not None and there.usable and not replace \
                    and (not same_files or all(recorded.values())):
                return "different"
            paths, sums = [], {}
            for name in unit.files:
                path = self.storage.local(f"{unit.path}/{name}")
                if path is None:
                    log(f"downloading {name}")
                    path = os.path.join(folder, name)
                    self.storage.download(f"{unit.path}/{name}", path)
                sums[name] = file_sha256(path)
                if recorded[name] not in (None, sums[name]):
                    raise DbaError(f"{unit.path}/{name} of the package repository {self.location} does not match its "
                                   "checksum: it is damaged or was changed. It was not copied.")
                paths.append(path)
            try:
                target.add(unit.product, unit.version, unit.platform, paths, replace=replace or (
                    there is not None and not there.usable), checksums=sums, log=log)
            except DbaError:
                if same_files and not replace:
                    return "different"
                raise
        return "copied"

    def _content_checksum(self, path: str) -> str:
        local = self.storage.local(path)
        try:
            if local is not None:
                return file_sha256(local)
            with tempfile.TemporaryDirectory(prefix="dba-package-") as folder:
                copy = os.path.join(folder, "package")
                self.storage.download(path, copy)
                return file_sha256(copy)
        except OSError as e:
            raise DbaError(f"{path} of the package repository {self.location} cannot be read: {e}") from e
