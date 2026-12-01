#!/usr/bin/env python3
# Companion code for "The Backend of Luck" - Chapter 24, Security and Compliance.
# https://thebackendofluck.com | https://github.com/thebackendofluck/book
# SPDX-License-Identifier: Apache-2.0
#
# FOR TESTING AND EVALUATION ONLY. NOT FOR PRODUCTION USE.
# Published to demonstrate the patterns explained in the book. This code is
# not certified for real-money gaming: operating a gambling platform requires
# your own licence, independent test-lab certification (GLI, eCOGRA or
# equivalent) and regulator approval.

"""
Encrypted Evidence Store: secure document storage with access logging.

Handles:
  - AES-256-GCM encryption of KYC documents at rest, one data key per
    player wrapped by a master key, nonce per encryption, player id and
    document id bound in as associated data
  - Content-addressable storage (SHA-256 dedup)
  - Access logging for every read/write (who, when, why)
  - Retention policy enforcement per jurisdiction
  - Secure deletion and crypto-shredding (destroy the player key)

Storage layout:
    /evidence/{case_id}/{document_id}.enc   — encrypted blob
    /evidence/{case_id}/manifest.json       — document index
    /evidence/access_log/                   — immutable access log

In production this wraps S3 + KMS or Azure Blob + Key Vault.
This implementation uses the local filesystem for book demonstration.
Requires the `cryptography` package (pip install cryptography).

Script reference for Chapter 24d.
"""

import base64
import hashlib
import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class StoredDocument:
    document_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    case_id: str = ""
    player_id: str = ""
    document_type: str = ""
    content_hash: str = ""
    encrypted_key_ref: str = ""  # id of the player data key, not key material
    storage_path: str = ""
    size_bytes: int = 0
    stored_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    retention_until: str = ""
    deleted: bool = False
    deleted_at: str = ""


@dataclass
class AccessLogEntry:
    log_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    document_id: str = ""
    case_id: str = ""
    actor: str = ""
    actor_role: str = ""
    action: str = ""  # STORE, RETRIEVE, DELETE, EXPORT
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    ip_address: str = ""
    success: bool = True
    details: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Encryption: one data key per player, wrapped by a master key
# ---------------------------------------------------------------------------

MASTER_KEY_ENV = "KYC_MASTER_KEY"  # base64 of 32 random bytes
BLOB_VERSION = b"KYC1"  # 4-byte format tag, followed by nonce and ciphertext
_NONCE_LEN = 12


class KeyDestroyedError(Exception):
    """The player's data key no longer exists, so the data cannot be read."""


class IntegrityError(Exception):
    """The blob, its context (player or document id) or a wrapped key was altered."""


def _aad(player_id: str, document_id: str) -> bytes:
    # Length-prefix the player id so ("ab", "c") and ("a", "bc") never collide.
    pid = player_id.encode()
    return b"kyc-doc|" + str(len(pid)).encode() + b"|" + pid + b"|" + document_id.encode()


class EncryptionProvider:
    """
    Envelope encryption with AES-256-GCM.

    master key   32 bytes, supplied by the caller or the KYC_MASTER_KEY env
                 variable. In production it lives in a KMS or HSM and the
                 wrap/unwrap calls below become KMS Encrypt/Decrypt calls.
    player key   32 random bytes per player. Only its wrapped form is kept.
    document     AES-256-GCM under the player key, fresh 12-byte nonce per
                 encryption, associated data = player id + document id.

    Erasing a player means deleting that player's wrapped key. Every blob
    of that player, including copies in backups, is then unreadable.

    If no master key is given and the env variable is unset, a random key
    is generated that lives only in this process. That is fine for tests and
    demos; anything written is lost on restart. A warning is logged.
    """

    def __init__(
        self,
        master_key: Optional[bytes] = None,
        key_dir: Optional[str] = None,
    ):
        if master_key is None:
            master_key = self._master_key_from_env()
        if master_key is None:
            logger.warning(
                "%s not set: using an ephemeral master key. Data written "
                "now cannot be read after this process exits.",
                MASTER_KEY_ENV,
            )
            master_key = AESGCM.generate_key(bit_length=256)
        if len(master_key) != 32:
            raise ValueError("master key must be exactly 32 bytes")
        self._master = AESGCM(master_key)
        self._key_dir = key_dir
        # player_id -> (key_id, nonce + wrapped key)
        self._wrapped: dict[str, tuple[str, bytes]] = {}
        if key_dir:
            os.makedirs(key_dir, exist_ok=True)

    @staticmethod
    def _master_key_from_env() -> Optional[bytes]:
        raw = os.environ.get(MASTER_KEY_ENV)
        if not raw:
            return None
        try:
            return base64.b64decode(raw.strip(), validate=True)
        except ValueError as exc:
            raise ValueError(f"{MASTER_KEY_ENV} is not valid base64") from exc

    # -- player keys --------------------------------------------------

    def _key_path(self, player_id: str) -> Optional[str]:
        if not self._key_dir:
            return None
        name = hashlib.sha256(player_id.encode()).hexdigest()
        return os.path.join(self._key_dir, f"{name}.key")

    def _wrap_aad(self, player_id: str) -> bytes:
        return b"kyc-player-key|" + player_id.encode()

    @staticmethod
    def _load_entry(path: str) -> tuple[str, bytes]:
        with open(path, "r") as f:
            doc = json.load(f)
        return doc["key_id"], base64.b64decode(doc["wrapped"])

    @staticmethod
    def _persist_entry(path: str, entry: tuple[str, bytes]) -> bool:
        """
        Write a wrapped key file. Returns False if one already exists.

        The file is written under a temporary name and then hard-linked into
        place. The link is atomic and fails if the target exists, so readers
        never see a half-written key and two writers cannot both win.
        """
        tmp = f"{path}.{uuid.uuid4().hex}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(
                    {"key_id": entry[0],
                     "wrapped": base64.b64encode(entry[1]).decode()},
                    f,
                )
            os.link(tmp, path)
        except FileExistsError:
            return False
        finally:
            os.unlink(tmp)
        return True

    def _player_key(self, player_id: str, create: bool) -> tuple[str, bytes]:
        """Return (key_id, plaintext player key); create it on first use."""
        entry = self._wrapped.get(player_id)
        path = self._key_path(player_id)
        if entry is None and path and os.path.exists(path):
            entry = self._load_entry(path)
            self._wrapped[player_id] = entry
        if entry is None:
            if not create:
                raise KeyDestroyedError(f"no key for player {player_id}")
            key = AESGCM.generate_key(bit_length=256)
            nonce = os.urandom(_NONCE_LEN)
            wrapped = nonce + self._master.encrypt(
                nonce, key, self._wrap_aad(player_id)
            )
            entry = (uuid.uuid4().hex[:16], wrapped)
            # Persist before caching. A key that is cached but not on disk
            # would encrypt documents nobody can read after a restart. If
            # another process created this player's key first, use theirs.
            if path and not self._persist_entry(path, entry):
                entry = self._load_entry(path)
            self._wrapped[player_id] = entry
        key_id, wrapped = entry
        try:
            key = self._master.decrypt(
                wrapped[:_NONCE_LEN], wrapped[_NONCE_LEN:],
                self._wrap_aad(player_id),
            )
        except InvalidTag as exc:
            raise IntegrityError("wrapped player key failed to verify") from exc
        return key_id, key

    def has_key(self, player_id: str) -> bool:
        path = self._key_path(player_id)
        return player_id in self._wrapped or bool(path and os.path.exists(path))

    def erase_player(self, player_id: str) -> bool:
        """Crypto-shredding: destroy the player's key. Returns True if one existed."""
        existed = self._wrapped.pop(player_id, None) is not None
        path = self._key_path(player_id)
        if path and os.path.exists(path):
            os.remove(path)
            existed = True
        return existed

    # -- documents ----------------------------------------------------

    def encrypt(
        self, plaintext: bytes, player_id: str, document_id: str
    ) -> tuple[bytes, str]:
        """Encrypt one document. Returns (blob, key_ref)."""
        key_id, key = self._player_key(player_id, create=True)
        nonce = os.urandom(_NONCE_LEN)
        ct = AESGCM(key).encrypt(nonce, plaintext, _aad(player_id, document_id))
        return BLOB_VERSION + nonce + ct, f"player-key:{key_id}"

    def decrypt(self, blob: bytes, player_id: str, document_id: str) -> bytes:
        """
        Decrypt one document. Raises KeyDestroyedError if the player was
        erased, IntegrityError if the blob or its context was altered.
        """
        head = len(BLOB_VERSION) + _NONCE_LEN
        if len(blob) < head + 16 or not blob.startswith(BLOB_VERSION):
            raise IntegrityError("not a valid encrypted blob")
        _, key = self._player_key(player_id, create=False)
        nonce = blob[len(BLOB_VERSION):head]
        try:
            return AESGCM(key).decrypt(
                nonce, blob[head:], _aad(player_id, document_id)
            )
        except InvalidTag as exc:
            raise IntegrityError(
                "authentication failed: blob, player or document id is wrong"
            ) from exc


# ---------------------------------------------------------------------------
# Evidence Store
# ---------------------------------------------------------------------------

class EvidenceStore:
    """
    Encrypted, audited document store for KYC evidence.

    Every operation is logged to an append-only access log.
    Documents are encrypted with envelope encryption: a data key per
    player, wrapped by a master key (KMS in production).
    """

    def __init__(
        self,
        storage_root: str = "/tmp/evidence-store",
        encryption_provider: Optional[EncryptionProvider] = None,
    ):
        self.storage_root = storage_root
        self.crypto = encryption_provider or EncryptionProvider()
        self._documents: dict[str, StoredDocument] = {}
        self._access_log: list[AccessLogEntry] = []
        os.makedirs(storage_root, exist_ok=True)

    # ── Store ──────────────────────────────────────────────

    def store(
        self,
        case_id: str,
        document_type: str,
        content: bytes,
        retention_years: int = 5,
        actor: str = "SYSTEM",
        actor_role: str = "SYSTEM",
        player_id: str = "",
    ) -> str:
        """
        Encrypt and store a document. Returns the document_id reference.

        player_id picks the data key and is bound into the ciphertext.
        It defaults to case_id, which is right when a case belongs to a
        single player.
        """
        player_id = player_id or case_id
        content_hash = hashlib.sha256(content).hexdigest()

        # Check for duplicate by hash
        existing = self._find_by_hash(case_id, content_hash)
        if existing:
            self._log_access(
                existing.document_id, case_id, actor, actor_role,
                "STORE_DEDUP", details={"content_hash": content_hash},
            )
            return existing.document_id

        # Encrypt (the document id is part of the associated data)
        doc_id = str(uuid.uuid4())
        ciphertext, key_ref = self.crypto.encrypt(content, player_id, doc_id)

        # Create storage path
        case_dir = os.path.join(self.storage_root, case_id)
        os.makedirs(case_dir, exist_ok=True)
        blob_path = os.path.join(case_dir, f"{doc_id}.enc")

        # Write encrypted blob
        with open(blob_path, "wb") as f:
            f.write(ciphertext)

        # Retention calculation
        retention_date = datetime.now(timezone.utc) + timedelta(
            days=retention_years * 365
        )

        doc = StoredDocument(
            document_id=doc_id,
            case_id=case_id,
            player_id=player_id,
            document_type=document_type,
            content_hash=content_hash,
            encrypted_key_ref=key_ref,
            storage_path=blob_path,
            size_bytes=len(content),
            retention_until=retention_date.isoformat(),
        )
        self._documents[doc_id] = doc

        # Update manifest
        self._write_manifest(case_id)

        self._log_access(
            doc_id, case_id, actor, actor_role, "STORE",
            details={
                "content_hash": content_hash,
                "size_bytes": len(content),
                "retention_until": doc.retention_until,
            },
        )

        logger.info(
            "Document stored: doc=%s case=%s type=%s size=%d",
            doc_id, case_id, document_type, len(content),
        )
        return doc_id

    # ── Retrieve ───────────────────────────────────────────

    def retrieve(
        self,
        document_id: str,
        actor: str,
        actor_role: str,
    ) -> Optional[bytes]:
        """
        Decrypt and return document content. Logs the access.
        """
        doc = self._documents.get(document_id)
        if not doc or doc.deleted:
            self._log_access(
                document_id, "", actor, actor_role, "RETRIEVE",
                success=False,
                details={"reason": "not_found_or_deleted"},
            )
            return None

        # Read encrypted blob
        if not os.path.exists(doc.storage_path):
            self._log_access(
                document_id, doc.case_id, actor, actor_role, "RETRIEVE",
                success=False,
                details={"reason": "blob_missing"},
            )
            return None

        with open(doc.storage_path, "rb") as f:
            ciphertext = f.read()

        try:
            plaintext = self.crypto.decrypt(
                ciphertext, doc.player_id, doc.document_id
            )
        except KeyDestroyedError:
            self._log_access(
                document_id, doc.case_id, actor, actor_role, "RETRIEVE",
                success=False, details={"reason": "key_destroyed"},
            )
            return None
        except IntegrityError:
            self._log_access(
                document_id, doc.case_id, actor, actor_role, "RETRIEVE",
                success=False, details={"reason": "integrity_check_failed"},
            )
            raise

        self._log_access(
            document_id, doc.case_id, actor, actor_role, "RETRIEVE",
            details={"size_bytes": len(plaintext)},
        )
        return plaintext

    # ── Secure deletion and crypto-shredding ───────────────

    def secure_delete(
        self,
        document_id: str,
        actor: str,
        actor_role: str,
        reason: str = "",
    ) -> bool:
        """
        Securely delete one document by:
        1. Overwriting the blob with random data
        2. Removing the file
        3. Marking it deleted and clearing the key reference
        4. Destroying the player key if this was the player's last live
           document (the key is shared, so it cannot go earlier)

        Returns True if deletion was performed.
        """
        doc = self._documents.get(document_id)
        if not doc or doc.deleted:
            return False

        self._check_retention(doc, actor, actor_role)
        self._shred_blob(doc, reason, actor, actor_role)

        still_live = any(
            d.player_id == doc.player_id and not d.deleted
            for d in self._documents.values()
        )
        if not still_live:
            self.crypto.erase_player(doc.player_id)
        return True

    def erase_player(
        self,
        player_id: str,
        actor: str,
        actor_role: str,
        reason: str = "",
    ) -> int:
        """
        Crypto-shred a player: destroy the player's data key, then remove
        the blobs. Blobs that survive elsewhere (backups, replicas) stay
        unreadable because the key is gone. Retention still applies: if any
        live document of this player is inside its retention period, the
        call raises and nothing is destroyed.

        Returns the number of documents erased.
        """
        docs = [
            d for d in self._documents.values()
            if d.player_id == player_id and not d.deleted
        ]
        for doc in docs:
            self._check_retention(doc, actor, actor_role)

        # Key first: from here on nothing of this player can be decrypted.
        self.crypto.erase_player(player_id)
        for doc in docs:
            self._shred_blob(doc, reason, actor, actor_role)
        self._log_access(
            "", "", actor, actor_role, "ERASE_PLAYER",
            details={"player_id": player_id, "documents": len(docs),
                     "reason": reason},
        )
        return len(docs)

    def _check_retention(
        self, doc: StoredDocument, actor: str, actor_role: str
    ) -> None:
        """Raise ValueError if the document is still inside retention."""
        if not doc.retention_until:
            return
        retention_date = datetime.fromisoformat(doc.retention_until)
        if datetime.now(timezone.utc) < retention_date:
            self._log_access(
                doc.document_id, doc.case_id, actor, actor_role, "DELETE",
                success=False,
                details={
                    "reason": "retention_not_expired",
                    "retention_until": doc.retention_until,
                },
            )
            raise ValueError(
                f"Cannot delete document {doc.document_id}: retention "
                f"expires {doc.retention_until}"
            )

    def _shred_blob(
        self, doc: StoredDocument, reason: str, actor: str, actor_role: str
    ) -> None:
        # Overwrite with random bytes, then remove
        if os.path.exists(doc.storage_path):
            size = os.path.getsize(doc.storage_path)
            with open(doc.storage_path, "wb") as f:
                f.write(os.urandom(size))
            os.remove(doc.storage_path)

        doc.deleted = True
        doc.deleted_at = datetime.now(timezone.utc).isoformat()
        doc.encrypted_key_ref = "[DESTROYED]"

        self._log_access(
            doc.document_id, doc.case_id, actor, actor_role, "DELETE",
            details={"reason": reason},
        )
        logger.info(
            "Document securely deleted: doc=%s case=%s reason=%s",
            doc.document_id, doc.case_id, reason,
        )

    # ── Retention compliance ───────────────────────────────

    def find_retention_violations(self) -> list[dict[str, Any]]:
        """
        Find documents that have passed their retention date but
        are still stored (need deletion), or documents approaching
        retention expiry (need review).
        """
        now = datetime.now(timezone.utc)
        violations = []
        for doc in self._documents.values():
            if doc.deleted or not doc.retention_until:
                continue
            retention_date = datetime.fromisoformat(doc.retention_until)
            days_remaining = (retention_date - now).days

            if days_remaining < 0:
                violations.append({
                    "document_id": doc.document_id,
                    "case_id": doc.case_id,
                    "type": "OVERDUE_DELETION",
                    "retention_until": doc.retention_until,
                    "days_overdue": abs(days_remaining),
                })
            elif days_remaining < 90:
                violations.append({
                    "document_id": doc.document_id,
                    "case_id": doc.case_id,
                    "type": "APPROACHING_EXPIRY",
                    "retention_until": doc.retention_until,
                    "days_remaining": days_remaining,
                })
        return violations

    # ── Export for regulatory requests ─────────────────────

    def export_case_documents(
        self,
        case_id: str,
        actor: str,
        actor_role: str,
    ) -> list[dict[str, Any]]:
        """Export all document metadata for a case (regulatory request)."""
        docs = [
            d for d in self._documents.values()
            if d.case_id == case_id and not d.deleted
        ]

        self._log_access(
            "", case_id, actor, actor_role, "EXPORT",
            details={"document_count": len(docs)},
        )

        return [asdict(d) for d in docs]

    # ── Access log queries ─────────────────────────────────

    def get_access_log(
        self,
        case_id: Optional[str] = None,
        document_id: Optional[str] = None,
        actor: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Query the access log with optional filters."""
        results = []
        for entry in reversed(self._access_log):
            if case_id and entry.case_id != case_id:
                continue
            if document_id and entry.document_id != document_id:
                continue
            if actor and entry.actor != actor:
                continue
            results.append(asdict(entry))
            if len(results) >= limit:
                break
        return results

    # ── Internal helpers ───────────────────────────────────

    def _find_by_hash(
        self, case_id: str, content_hash: str
    ) -> Optional[StoredDocument]:
        for doc in self._documents.values():
            if (
                doc.case_id == case_id
                and doc.content_hash == content_hash
                and not doc.deleted
            ):
                return doc
        return None

    def _write_manifest(self, case_id: str) -> None:
        case_docs = [
            asdict(d)
            for d in self._documents.values()
            if d.case_id == case_id and not d.deleted
        ]
        manifest_path = os.path.join(
            self.storage_root, case_id, "manifest.json"
        )
        os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
        with open(manifest_path, "w") as f:
            json.dump(
                {"case_id": case_id, "documents": case_docs},
                f, indent=2,
            )

    def _log_access(
        self,
        document_id: str,
        case_id: str,
        actor: str,
        actor_role: str,
        action: str,
        success: bool = True,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        entry = AccessLogEntry(
            document_id=document_id,
            case_id=case_id,
            actor=actor,
            actor_role=actor_role,
            action=action,
            success=success,
            details=details or {},
        )
        self._access_log.append(entry)
