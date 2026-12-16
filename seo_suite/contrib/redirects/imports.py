"""Import state (F09): uploads kept between admin requests, resumable command runs, cleanup.

An admin upload is stored under :data:`UPLOAD_DIR`, named by its import's random
token, in the storage ``SEO_SUITE["REDIRECTS_IMPORT_STORAGE"]`` names (a
``STORAGES`` alias; ``None``, the default, is Django's ``default_storage``).
Each request imports a slice of it and the file is deleted when the import ends
or is cancelled. Leftovers (an import nobody finished) go after
:data:`RETENTION_DAYS` with ``seo_purge imports``, which also removes stored
files whose import row is gone (:func:`remove_orphan_files`).
"""

from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.core.files.storage import default_storage, storages
from django.utils import timezone

from ...conf import get_settings
from .models import RedirectImport

logger = logging.getLogger("seo_suite")

UPLOAD_DIR = "seo_suite_redirects/imports"
#: Largest file the admin accepts (bytes). The command has no cap: its files come from the server.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
#: Days an import's row (and stored upload) is kept after its last step.
RETENTION_DAYS = 1
#: Files younger than this are never removed as orphans (an upload may be saving right now).
ORPHAN_GRACE = timedelta(hours=1)


def new_token() -> str:
    return secrets.token_hex(16)


def upload_storage():
    """The storage of uploaded import files: the ``REDIRECTS_IMPORT_STORAGE`` alias, or ``default_storage``.

    Raises ``InvalidStorageError`` for an alias ``STORAGES`` does not define (check ``E023``).
    """
    alias = get_settings().get("REDIRECTS_IMPORT_STORAGE")
    return default_storage if alias is None else storages[alias]


def store_upload(upload, token: str) -> str:
    """Save an uploaded file for its import; returns the storage name."""
    return upload_storage().save(f"{UPLOAD_DIR}/{token}.upload", upload)


def open_stored(name: str):
    return upload_storage().open(name, "rb")


def delete_stored(name: str) -> None:
    if not name:
        return
    try:
        upload_storage().delete(name)
    except Exception:  # noqa: BLE001 - a storage error must not fail the import or the purge
        logger.exception("seo_suite: could not delete the stored import file %s", name)


def finish(job: RedirectImport) -> None:
    """An import ended: its stored upload is no longer needed (the row stays for its report)."""
    if job.file_name:
        delete_stored(job.file_name)
        RedirectImport.objects.filter(pk=job.pk).update(file_name="")
        job.file_name = ""


def discard(job: RedirectImport) -> None:
    """Cancel an import: delete its stored upload and its row."""
    delete_stored(job.file_name)
    RedirectImport.objects.filter(pk=job.pk).delete()


def command_job(fingerprint: str, options_key: str) -> RedirectImport | None:
    """The latest command import of the same file with the same options, if any."""
    return (
        RedirectImport.objects.filter(fingerprint=fingerprint, options_key=options_key, user_id__isnull=True)
        .order_by("-pk")
        .first()
    )


def remove_orphan_files() -> int:
    """Delete stored uploads whose import row is gone or finished (``seo_purge imports`` runs it)."""
    try:
        storage = upload_storage()
        _dirs, files = storage.listdir(UPLOAD_DIR)
    except (FileNotFoundError, NotImplementedError):
        return 0
    except Exception:  # noqa: BLE001
        logger.exception("seo_suite: could not list %s", UPLOAD_DIR)
        return 0
    tokens = {name.split(".", 1)[0]: name for name in files}
    live = set(
        RedirectImport.objects.filter(token__in=list(tokens)[:500], phase__in=["rows", "sweep"]).values_list(
            "token", flat=True
        )
    )
    cutoff = timezone.now() - ORPHAN_GRACE
    removed = 0
    for token, name in list(tokens.items())[:500]:
        path = f"{UPLOAD_DIR}/{name}"
        if token in live or _modified(storage, path) > cutoff:
            continue
        delete_stored(path)
        removed += 1
    return removed


def _modified(storage, path: str):
    try:
        return storage.get_modified_time(path)
    except Exception:  # noqa: BLE001 - a storage without times: treat the file as old
        return timezone.now() - ORPHAN_GRACE * 2
