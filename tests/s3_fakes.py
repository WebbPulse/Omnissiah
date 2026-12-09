"""An in-memory stand-in for the slice of a boto3 S3 client that `S3SessionStore` uses.

It keeps S3's semantics where the store depends on them: `If-None-Match: *` refuses to
overwrite a key, listings are sorted and paginated, honour `StartAfter` and group by a
delimiter, and failures are raised as errors carrying a boto3-shaped `response`.
"""

from __future__ import annotations

import io
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Mapping

EPOCH = datetime(2026, 12, 9, tzinfo=UTC)


class FakeClientError(Exception):
    """A client error shaped like botocore's `ClientError`.

    Attributes:
        response: The error response, holding the code under `Error.Code`.
    """

    def __init__(self, code: str) -> None:
        """Create an error with an S3 error code.

        Args:
            code: The code, such as `PreconditionFailed`.
        """
        super().__init__(code)
        self.response: dict[str, object] = {"Error": {"Code": code}}


@dataclass
class FakeS3:
    """A single-bucket, thread-safe, in-memory S3.

    Attributes:
        objects: Every stored object's bytes and write time, by key.
        page_size: How many keys one listing page holds.
        put_error: A code every `put_object` fails with, when set.
        put_raises: An error every `put_object` raises as is, when set.
        delete_errors: Whether `delete_objects` reports every key as failed.
        bodiless: Whether `get_object` answers without a `Body`.
        puts: How many `put_object` calls were made.
    """

    objects: dict[str, tuple[bytes, datetime]] = field(
        default_factory=dict[str, tuple[bytes, datetime]]
    )
    page_size: int = 1000
    put_error: str | None = None
    put_raises: Exception | None = None
    delete_errors: bool = False
    bodiless: bool = False
    puts: int = 0
    _clock: int = 0
    _guard: threading.Lock = field(default_factory=threading.Lock)

    def put_object(
        self,
        *,
        Bucket: str,  # noqa: ARG002, N803
        Key: str,  # noqa: N803
        Body: bytes,  # noqa: N803
        IfNoneMatch: str,  # noqa: N803
        ContentType: str,  # noqa: ARG002, N803
    ) -> Mapping[str, object]:
        """Store an object, refusing to overwrite when `IfNoneMatch` is `*`.

        Args:
            Bucket: Ignored; the fake has one bucket.
            Key: The object key.
            Body: The bytes.
            IfNoneMatch: `*` to refuse an existing key.
            ContentType: Ignored.

        Returns:
            An empty response.

        Raises:
            FakeClientError: With `put_error` when set, or `PreconditionFailed` when the
                key exists.
            Exception: `put_raises`, when set.
        """
        with self._guard:
            self.puts += 1
            if self.put_raises is not None:
                raise self.put_raises
            if self.put_error is not None:
                raise FakeClientError(self.put_error)
            if IfNoneMatch == "*" and Key in self.objects:
                code = "PreconditionFailed"
                raise FakeClientError(code)
            self._clock += 1
            self.objects[Key] = (Body, EPOCH + timedelta(seconds=self._clock))
            return {}

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]:  # noqa: ARG002, N803
        """Read an object.

        Args:
            Bucket: Ignored.
            Key: The object key.

        Returns:
            The response with a readable `Body`, or without one when `bodiless`.

        Raises:
            FakeClientError: `NoSuchKey` if the key is missing.
        """
        with self._guard:
            if Key not in self.objects:
                code = "NoSuchKey"
                raise FakeClientError(code)
            if self.bodiless:
                return {}
            return {"Body": io.BytesIO(self.objects[Key][0])}

    def list_objects_v2(self, **kwargs: str) -> Mapping[str, object]:
        """List one page of keys under a prefix, in key order.

        Args:
            **kwargs: `Prefix`, and optionally `Delimiter`, `StartAfter` and
                `ContinuationToken`.

        Returns:
            The page.
        """
        prefix = kwargs.get("Prefix", "")
        after = max(kwargs.get("StartAfter", ""), kwargs.get("ContinuationToken", ""))
        delimiter = kwargs.get("Delimiter")
        with self._guard:
            keys = sorted(key for key in self.objects if key.startswith(prefix) and key > after)
            if delimiter is not None:
                prefixes = sorted(
                    {
                        prefix + key.removeprefix(prefix).split(delimiter)[0] + delimiter
                        for key in keys
                        if delimiter in key.removeprefix(prefix)
                    }
                )
                return {"CommonPrefixes": [{"Prefix": item} for item in prefixes]}
            page = keys[: self.page_size]
            response: dict[str, object] = {
                "Contents": [{"Key": key, "LastModified": self.objects[key][1]} for key in page],
                "IsTruncated": len(keys) > len(page),
            }
            if len(keys) > len(page):
                response["NextContinuationToken"] = page[-1]
            return response

    def delete_objects(
        self,
        *,
        Bucket: str,  # noqa: ARG002, N803
        Delete: Mapping[str, object],  # noqa: N803
    ) -> Mapping[str, object]:
        """Delete keys, or report them all as failed when `delete_errors` is set.

        Args:
            Bucket: Ignored.
            Delete: `Objects`, a list of `{"Key": ...}`.

        Returns:
            The response, with `Errors` when `delete_errors` is set.
        """
        targets = Delete.get("Objects")
        keys: list[str] = []
        if isinstance(targets, list):
            for target in cast("list[object]", targets):
                if not isinstance(target, dict):
                    continue
                key = cast("dict[str, object]", target).get("Key")
                if isinstance(key, str):
                    keys.append(key)
        with self._guard:
            if self.delete_errors:
                return {"Errors": [{"Key": key, "Code": "AccessDenied"} for key in keys]}
            for key in keys:
                self.objects.pop(key, None)
            return {}
