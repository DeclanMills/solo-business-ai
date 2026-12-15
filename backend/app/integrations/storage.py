"""File storage backends for deliverables (Milestone 10).

* ``LocalStorage``: files under ``DELIVERABLES_STORAGE_DIR`` (local testing).
  Has no signed URLs, so buyer downloads are streamed through the API.
* ``SupabaseStorage``: a PRIVATE Supabase Storage bucket. Required on Railway,
  where the API and the worker run in separate containers with no shared disk.
  Buyers get short-lived signed URLs; the service-role key never leaves the backend.
"""

from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from app.config import Settings


class StorageError(RuntimeError):
    pass


class StorageBackend(Protocol):
    name: str

    def put(self, key: str, data: bytes, mime_type: str) -> None: ...

    def get(self, key: str) -> bytes: ...

    def exists(self, key: str) -> bool: ...

    def signed_url(self, key: str, *, expires_in: int, download_name: str) -> str | None: ...


def _check_key(key: str) -> str:
    parts = key.split("/")
    if not key or key.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\\" in key:
        raise StorageError("Invalid storage key.")
    return key


class LocalStorage:
    name = "local"

    def __init__(self, root: str) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        candidate = (self.root / _check_key(key)).resolve()
        if not candidate.is_relative_to(self.root) or candidate == self.root:
            raise StorageError("Storage key escapes the storage root.")
        return candidate

    def put(self, key: str, data: bytes, mime_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.exists():
            raise StorageError("File is missing from storage.")
        return path.read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def signed_url(self, key: str, *, expires_in: int, download_name: str) -> str | None:
        return None  # served through the API instead


class SupabaseStorage:
    name = "supabase"

    def __init__(
        self,
        *,
        url: str,
        service_role_key: str,
        bucket: str,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.base = url.rstrip("/") + "/storage/v1"
        self.bucket = bucket
        self._key = service_role_key
        self._transport = transport
        self._timeout = timeout

    def _client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self._timeout,
            transport=self._transport,
            headers={"Authorization": f"Bearer {self._key}", "apikey": self._key},
        )

    def _object_url(self, key: str, prefix: str = "object") -> str:
        return f"{self.base}/{prefix}/{self.bucket}/{quote(_check_key(key))}"

    def put(self, key: str, data: bytes, mime_type: str) -> None:
        with self._client() as c:
            r = c.post(
                self._object_url(key),
                content=data,
                headers={"Content-Type": mime_type, "x-upsert": "true"},
            )
        if r.status_code >= 400:
            raise StorageError(f"Supabase upload failed ({r.status_code}).")

    def get(self, key: str) -> bytes:
        with self._client() as c:
            r = c.get(self._object_url(key, "object/authenticated"))
        if r.status_code >= 400:
            raise StorageError(f"Supabase download failed ({r.status_code}).")
        return r.content

    def exists(self, key: str) -> bool:
        with self._client() as c:
            r = c.head(self._object_url(key, "object/authenticated"))
        return r.status_code < 400

    def signed_url(self, key: str, *, expires_in: int, download_name: str) -> str | None:
        with self._client() as c:
            r = c.post(self._object_url(key, "object/sign"), json={"expiresIn": expires_in})
        if r.status_code >= 400:
            raise StorageError(f"Supabase signed URL failed ({r.status_code}).")
        signed = r.json().get("signedURL") or r.json().get("signedUrl")
        if not signed:
            raise StorageError("Supabase did not return a signed URL.")
        sep = "&" if "?" in signed else "?"
        return f"{self.base}{signed}{sep}download={quote(download_name)}"

    def bucket_info(self) -> dict:
        with self._client() as c:
            r = c.get(f"{self.base}/bucket/{self.bucket}")
        if r.status_code >= 400:
            raise StorageError(f"Bucket '{self.bucket}' not reachable ({r.status_code}).")
        return r.json()


_override: StorageBackend | None = None


def set_storage_override(backend: StorageBackend | None) -> None:
    """Tests only: force a specific backend."""
    global _override
    _override = backend


def get_storage(settings: Settings) -> StorageBackend:
    if _override is not None:
        return _override
    if settings.storage_backend == "supabase":
        if settings.supabase_url is None or settings.supabase_service_role_key is None:
            raise StorageError("Supabase storage is not configured.")
        return SupabaseStorage(
            url=settings.supabase_url,
            service_role_key=settings.supabase_service_role_key.get_secret_value(),
            bucket=settings.supabase_storage_bucket,
        )
    return LocalStorage(settings.deliverables_storage_dir)
