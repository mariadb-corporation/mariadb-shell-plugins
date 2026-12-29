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

"""A package repository in an S3 bucket, or in any service that speaks S3.

The objects' keys are the paths of :mod:`.layout` below the repository's
prefix, so the bucket's listing says what there is, as the folders of
:mod:`.storage` do. The four requests needed are signed here (AWS Signature
Version 4, path-style addresses): the shell ships no S3 client for Python.

S3 has no rename, so a unit cannot appear at once. Its checksum files are
written first, and a unit with a checksum file whose package is missing is
``incomplete`` (:func:`.layout.read`) until the last package is there.
"""

# cSpell:ignore MariaDB httpx amz

import datetime
import hashlib
import hmac
import os
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ElementTree

from dba_plugin.dba_core.lib.general import DbaError
from dba_plugin.dba_core.lib.packages import layout
from dba_plugin.dba_core.lib.packages.storage import exists_already, not_a_repository

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_BLOCK = 1024 * 1024
# How long the service may stay silent, in seconds. It answers an upload only
# once it has stored it, which takes longer for a large package.
TIMEOUT = 20
UPLOAD_TIMEOUT = 300
# How long a listing is reused, in seconds: one operation asks for it many times.
LISTING_LIFETIME = 10
# The largest object a single PUT takes at AWS.
MAX_PUT = 5 * 1024 ** 3


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def sign(method: str, url: str, headers: dict, sha256: str, target: dict, now: datetime.datetime) -> dict:
    """The headers of a signed request: those given with the date, the
    body's checksum and the signature.

    Args:
        method (str): The request's method.
        url (str): Its URL, path and query percent-encoded.
        headers (dict): Further headers to send and sign.
        sha256 (str): The body's SHA-256.
        target (dict): ``region``, ``access_key_id``, ``secret_access_key``.
        now (datetime): The time in UTC.
    """
    parts = urllib.parse.urlsplit(url)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    headers = {**headers, "x-amz-date": stamp, "x-amz-content-sha256": sha256}
    signed = {"host": parts.netloc, **{name.lower(): " ".join(str(v).split()) for name, v in headers.items()}}
    names = ";".join(sorted(signed))
    query = "&".join(sorted(parts.query.split("&"))) if parts.query else ""
    request = "\n".join([method, parts.path or "/", query,
                         *[f"{name}:{signed[name]}" for name in sorted(signed)], "", names, sha256])
    scope = f"{day}/{target['region']}/s3/aws4_request"
    text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode("utf-8")).hexdigest()])
    key = f"AWS4{target['secret_access_key']}".encode("utf-8")
    for part in (day, target["region"], "s3", "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()
    return {**headers, "Authorization": f"AWS4-HMAC-SHA256 Credential={target['access_key_id']}/{scope}, "
                                        f"SignedHeaders={names}, Signature={signature}"}


class S3Storage:
    """See the module's docstring; the methods are those of :mod:`.storage`.

    Args:
        target (dict): The stored S3 target, with its credentials
            (:func:`~..s3_targets.read_target`).
        prefix (str): The repository's prefix in the bucket.
    """

    def __init__(self, target: dict, prefix: str = ""):
        self._target = target
        self._prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        endpoint = target.get("endpoint") or f"https://s3.{target['region']}.amazonaws.com"
        self._base = f"{endpoint}/{target['bucket']}"
        self.location = f"s3://{target['bucket']}/{self._prefix}".rstrip("/")
        self._listing, self._listed = None, 0.0
        self._guard = threading.Lock()

    # --- Requests

    def _url(self, key: str = "", query: dict | None = None) -> str:
        url = f"{self._base}/{urllib.parse.quote(key, safe='/-_.~')}" if key else self._base
        if query:
            url += "?" + "&".join(f"{k}={urllib.parse.quote(str(v), safe='-_.~')}" for k, v in sorted(query.items()))
        return url

    def _send(self, method: str, url: str, what: str, body=None, sha256: str = _EMPTY_SHA256, size: int = 0,
              into=None, missing_ok: bool = False):
        """Sends one request; its body as bytes, or written to the file
        ``into``. None where the object is missing and ``missing_ok``."""
        import httpx2

        headers = {"Content-Length": str(size)} if body is not None else {}
        now = datetime.datetime.now(datetime.timezone.utc)
        headers = sign(method, url, headers, sha256, self._target, now)
        try:
            with httpx2.Client(timeout=UPLOAD_TIMEOUT if size > _BLOCK else TIMEOUT) as client, \
                    client.stream(method, url, headers=headers, content=body) as response:
                if response.status_code == 404 and missing_ok:
                    return None
                if response.status_code >= 300:
                    raise DbaError(f"{what} failed at {self.location}: {_reason(response.status_code, response.read())}")
                if into is None:
                    return response.read()
                for block in response.iter_bytes(_BLOCK):
                    into.write(block)
                return b""
        except httpx2.HTTPError as e:
            raise DbaError(f"{what} failed: the S3 service of {self.location} does not answer "
                           f"({type(e).__name__}: {e}).") from e

    # --- The storage

    def files(self) -> dict:
        with self._guard:
            if self._listing is None or time.monotonic() - self._listed > LISTING_LIFETIME:
                self._listing, self._listed = self._list(), time.monotonic()
            return dict(self._listing)

    def _list(self) -> dict:
        found, marked, token = {}, False, None
        while True:
            query = {"list-type": "2", "prefix": self._prefix, **({"continuation-token": token} if token else {})}
            root = _xml(self._send("GET", self._url(query=query), "Listing the packages"), self.location)
            for entry in root.iterfind("{*}Contents"):
                path = (entry.findtext("{*}Key") or "")[len(self._prefix):]
                marked = marked or path == layout.MARKER
                if path and not path.endswith("/") and not any(p.startswith(".") for p in path.split("/")):
                    found[path] = int(entry.findtext("{*}Size") or 0)
            token = root.findtext("{*}NextContinuationToken")
            if root.findtext("{*}IsTruncated") != "true" or not token:
                break
        if not marked:
            raise not_a_repository(self.location)
        return found

    def _changed(self) -> None:
        with self._guard:
            self._listing = None

    def create(self) -> None:
        if self._send("GET", self._url(self._prefix + layout.MARKER), "Reading the repository", missing_ok=True) is None:
            self.put(layout.MARKER, (layout.LAYOUT_VERSION + "\n").encode("utf-8"))

    def read(self, path: str) -> bytes:
        return self._send("GET", self._url(self._prefix + path), f"Reading {path}")

    def local(self, path: str) -> None:
        return None

    def download(self, path: str, target: str) -> None:
        with open(target, "wb") as f:
            self._send("GET", self._url(self._prefix + path), f"Downloading {path}", into=f)

    def put(self, path: str, data: bytes) -> None:
        self._send("PUT", self._url(self._prefix + path), f"Writing {path}", body=data,
                   sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        self._changed()

    def _delete(self, path: str) -> None:
        self._send("DELETE", self._url(self._prefix + path), f"Deleting {path}", missing_ok=True)
        self._changed()

    def _delete_all(self, paths) -> None:
        # the packages first: a checksum file without its package marks the unit as incomplete
        for path in sorted(paths, key=lambda p: p.endswith(layout.CHECKSUM_SUFFIX)):
            self._delete(path)

    def remove_unit(self, path: str) -> None:
        self._changed()
        self._delete_all([p for p in self.files() if p.startswith(path + "/")])

    def put_unit(self, path: str, files: dict, checksums: dict, replace: bool = False) -> None:
        """As :meth:`.storage.FolderStorage.put_unit`; the unit is
        ``incomplete`` until its last package is uploaded."""
        self._changed()
        there = [p for p in self.files() if p.startswith(path + "/")]
        if there and not replace:
            raise exists_already(path, self.location)
        for name, source in files.items():
            if os.path.getsize(source) > MAX_PUT:
                raise DbaError(f"{name} is larger than the 5 GB one upload to S3 takes.")
        self._delete_all(there)
        for name in files:
            self.put(f"{path}/{name}{layout.CHECKSUM_SUFFIX}", layout.checksum_text(checksums[name], name))
        for name, source in files.items():
            with open(source, "rb") as f:
                self._send("PUT", self._url(f"{self._prefix}{path}/{name}"), f"Uploading {name}",
                           body=iter(lambda f=f: f.read(_BLOCK), b""), sha256=checksums[name],
                           size=os.path.getsize(source))
        self._changed()


def _xml(data: bytes, location: str):
    if re.search(rb"<!DOCTYPE|<!ENTITY", data):
        raise DbaError(f"{location} gave an answer that is no S3 listing.")
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as e:
        raise DbaError(f"{location} gave an answer that is no S3 listing: {e}") from e


def _reason(status: int, body: bytes) -> str:
    """What an S3 error says, without what it echoes of the request."""
    code = re.search(rb"<Code>([A-Za-z0-9.]{1,64})</Code>", body or b"")
    return f"HTTP {status}" + (f", {code.group(1).decode('ascii')}" if code else "")
