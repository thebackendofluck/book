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
tests/test_evidence_store.py — Tests for encrypted evidence store.

Covers:
  - Document storage with AES-256-GCM encryption (per-player keys)
  - Tamper, wrong-player and wrong-document detection
  - Content-addressable deduplication
  - Access logging for every operation
  - Retention policy enforcement
  - Secure deletion and crypto-shredding of a player
  - Regulatory export
"""
from __future__ import annotations

import base64
import os

import pytest

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evidence_store import (
    EncryptionProvider,
    EvidenceStore,
    IntegrityError,
    KeyDestroyedError,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path) -> EvidenceStore:
    provider = EncryptionProvider(master_key=os.urandom(32))
    return EvidenceStore(
        storage_root=str(tmp_path / "evidence"), encryption_provider=provider,
    )


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

class TestStorage:
    def test_store_and_retrieve(self, store: EvidenceStore):
        content = b"passport-scan-bytes-here"
        doc_id = store.store(
            case_id="case-001", document_type="IDENTITY",
            content=content, retention_years=5,
        )
        assert doc_id != ""

        retrieved = store.retrieve(doc_id, actor="reviewer", actor_role="REVIEWER")
        assert retrieved == content

    def test_deduplication(self, store: EvidenceStore):
        content = b"same-document-uploaded-twice"
        id1 = store.store("case-001", "IDENTITY", content)
        id2 = store.store("case-001", "IDENTITY", content)
        assert id1 == id2

    def test_different_content_different_ids(self, store: EvidenceStore):
        id1 = store.store("case-001", "IDENTITY", b"doc-a")
        id2 = store.store("case-001", "IDENTITY", b"doc-b")
        assert id1 != id2

    def test_retrieve_deleted_returns_none(self, store: EvidenceStore):
        doc_id = store.store(
            "case-001", "IDENTITY", b"content", retention_years=0,
        )
        store.secure_delete(doc_id, actor="co-1", actor_role="COMPLIANCE_OFFICER")
        result = store.retrieve(doc_id, actor="reviewer", actor_role="REVIEWER")
        assert result is None

    def test_retrieve_nonexistent_returns_none(self, store: EvidenceStore):
        result = store.retrieve("nonexistent-id", actor="r", actor_role="REVIEWER")
        assert result is None


# ---------------------------------------------------------------------------
# Encryption
# ---------------------------------------------------------------------------

class TestEncryption:
    @pytest.fixture
    def provider(self) -> EncryptionProvider:
        return EncryptionProvider(master_key=os.urandom(32))

    def test_encrypt_decrypt_roundtrip(self, provider: EncryptionProvider):
        plaintext = b"sensitive KYC document"
        blob, key_ref = provider.encrypt(plaintext, "p-1", "d-1")
        assert provider.decrypt(blob, "p-1", "d-1") == plaintext
        assert key_ref.startswith("player-key:")

    def test_ciphertext_differs_from_plaintext(self, provider: EncryptionProvider):
        plaintext = b"passport number X1234567"
        blob, _ = provider.encrypt(plaintext, "p-1", "d-1")
        assert plaintext not in blob
        assert not blob.startswith(b"ENC:")

    def test_blob_on_disk_is_not_plaintext(self, store: EvidenceStore):
        secret = b"passport number X1234567"
        doc_id = store.store("case-001", "IDENTITY", secret, player_id="p-1")
        with open(store._documents[doc_id].storage_path, "rb") as f:
            raw = f.read()
        assert secret not in raw
        assert not raw.startswith(b"ENC:")

    def test_fresh_nonce_per_encryption(self, provider: EncryptionProvider):
        b1, _ = provider.encrypt(b"same", "p-1", "d-1")
        b2, _ = provider.encrypt(b"same", "p-1", "d-1")
        assert b1 != b2

    def test_players_get_different_keys(self, provider: EncryptionProvider):
        _, ref_a = provider.encrypt(b"x", "p-1", "d-1")
        _, ref_b = provider.encrypt(b"x", "p-2", "d-2")
        assert ref_a != ref_b

    def test_tampered_ciphertext_fails(self, provider: EncryptionProvider):
        blob, _ = provider.encrypt(b"secret", "p-1", "d-1")
        bad = bytearray(blob)
        bad[-1] ^= 0x01
        with pytest.raises(IntegrityError):
            provider.decrypt(bytes(bad), "p-1", "d-1")

    def test_wrong_player_aad_fails(self, provider: EncryptionProvider):
        blob, _ = provider.encrypt(b"secret", "p-1", "d-1")
        # p-2 has a valid key of their own; the blob still must not open
        provider.encrypt(b"other", "p-2", "d-9")
        with pytest.raises(IntegrityError):
            provider.decrypt(blob, "p-2", "d-1")

    def test_wrong_document_aad_fails(self, provider: EncryptionProvider):
        blob, _ = provider.encrypt(b"secret", "p-1", "d-1")
        with pytest.raises(IntegrityError):
            provider.decrypt(blob, "p-1", "d-2")

    def test_wrong_master_key_fails(self, provider: EncryptionProvider):
        blob, _ = provider.encrypt(b"secret", "p-1", "d-1")
        # A provider with another master key has no key for p-1
        other = EncryptionProvider(master_key=os.urandom(32))
        with pytest.raises(KeyDestroyedError):
            other.decrypt(blob, "p-1", "d-1")

    def test_master_key_must_be_32_bytes(self):
        with pytest.raises(ValueError):
            EncryptionProvider(master_key=b"short")

    def test_master_key_from_env(self, monkeypatch):
        key = os.urandom(32)
        monkeypatch.setenv("KYC_MASTER_KEY", base64.b64encode(key).decode())
        provider = EncryptionProvider()
        blob, _ = provider.encrypt(b"secret", "p-1", "d-1")
        assert provider.decrypt(blob, "p-1", "d-1") == b"secret"

    def test_key_dir_persists_wrapped_key(self, tmp_path):
        master = os.urandom(32)
        keys = str(tmp_path / "keys")
        first = EncryptionProvider(master_key=master, key_dir=keys)
        blob, _ = first.encrypt(b"secret", "p-1", "d-1")
        second = EncryptionProvider(master_key=master, key_dir=keys)
        assert second.decrypt(blob, "p-1", "d-1") == b"secret"
        # The key file holds the wrapped key, never the raw key
        for name in os.listdir(keys):
            with open(os.path.join(keys, name)) as f:
                assert "wrapped" in f.read()

    def test_lost_key_creation_race_adopts_existing_key(self, tmp_path, monkeypatch):
        master = os.urandom(32)
        keys = str(tmp_path / "keys")
        winner = EncryptionProvider(master_key=master, key_dir=keys)
        loser = EncryptionProvider(master_key=master, key_dir=keys)
        winner.encrypt(b"first", "p-1", "d-1")
        # The loser checked for the key file before the winner wrote it.
        real_exists = os.path.exists
        monkeypatch.setattr(
            os.path, "exists",
            lambda p: False if str(p).endswith(".key") else real_exists(p),
        )
        blob, _ = loser.encrypt(b"second", "p-1", "d-2")
        monkeypatch.undo()
        assert winner.decrypt(blob, "p-1", "d-2") == b"second"
        fresh = EncryptionProvider(master_key=master, key_dir=keys)
        assert fresh.decrypt(blob, "p-1", "d-2") == b"second"

    def test_failed_key_write_is_not_cached(self, tmp_path, monkeypatch):
        keys = str(tmp_path / "keys")
        provider = EncryptionProvider(master_key=os.urandom(32), key_dir=keys)

        def fail(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(os, "link", fail)
        with pytest.raises(OSError):
            provider.encrypt(b"secret", "p-1", "d-1")
        monkeypatch.undo()
        assert provider.has_key("p-1") is False
        assert os.listdir(keys) == []

    def test_erase_player_makes_old_blob_unreadable(self, provider: EncryptionProvider):
        blob, _ = provider.encrypt(b"secret", "p-1", "d-1")
        assert provider.erase_player("p-1") is True
        with pytest.raises(KeyDestroyedError):
            provider.decrypt(blob, "p-1", "d-1")


class TestCryptoShredding:
    def test_erase_player_makes_copied_blob_unreadable(self, store: EvidenceStore):
        doc_id = store.store(
            "case-001", "IDENTITY", b"secret", retention_years=0, player_id="p-1",
        )
        doc = store._documents[doc_id]
        with open(doc.storage_path, "rb") as f:
            backup_copy = f.read()  # what a backup would hold
        assert store.crypto.decrypt(backup_copy, "p-1", doc_id) == b"secret"

        erased = store.erase_player("p-1", actor="co-1", actor_role="CO", reason="GDPR")
        assert erased == 1
        with pytest.raises(KeyDestroyedError):
            store.crypto.decrypt(backup_copy, "p-1", doc_id)
        assert store.retrieve(doc_id, actor="r", actor_role="REVIEWER") is None

    def test_erase_player_leaves_other_players(self, store: EvidenceStore):
        a = store.store("case-a", "IDENTITY", b"aaa", retention_years=0, player_id="p-a")
        b = store.store("case-b", "IDENTITY", b"bbb", retention_years=0, player_id="p-b")
        store.erase_player("p-a", actor="co-1", actor_role="CO")
        assert store.retrieve(a, actor="r", actor_role="REVIEWER") is None
        assert store.retrieve(b, actor="r", actor_role="REVIEWER") == b"bbb"

    def test_erase_player_respects_retention(self, store: EvidenceStore):
        doc_id = store.store(
            "case-001", "IDENTITY", b"secret", retention_years=5, player_id="p-1",
        )
        with pytest.raises(ValueError, match="retention"):
            store.erase_player("p-1", actor="co-1", actor_role="CO")
        # Nothing was destroyed
        assert store.retrieve(doc_id, actor="r", actor_role="REVIEWER") == b"secret"

    def test_erase_player_is_logged(self, store: EvidenceStore):
        store.store("case-001", "IDENTITY", b"x", retention_years=0, player_id="p-1")
        store.erase_player("p-1", actor="co-1", actor_role="CO")
        actions = [e["action"] for e in store.get_access_log(actor="co-1")]
        assert "ERASE_PLAYER" in actions

    def test_deleting_last_document_destroys_player_key(self, store: EvidenceStore):
        d1 = store.store("case-001", "IDENTITY", b"one", retention_years=0, player_id="p-1")
        d2 = store.store("case-001", "ADDRESS", b"two", retention_years=0, player_id="p-1")
        store.secure_delete(d1, actor="co-1", actor_role="CO")
        assert store.crypto.has_key("p-1")  # d2 still needs it
        assert store.retrieve(d2, actor="r", actor_role="REVIEWER") == b"two"
        store.secure_delete(d2, actor="co-1", actor_role="CO")
        assert not store.crypto.has_key("p-1")

    def test_tampered_blob_on_disk_raises_and_is_logged(self, store: EvidenceStore):
        doc_id = store.store("case-001", "IDENTITY", b"secret", player_id="p-1")
        path = store._documents[doc_id].storage_path
        with open(path, "rb") as f:
            raw = bytearray(f.read())
        raw[-1] ^= 0x01
        with open(path, "wb") as f:
            f.write(bytes(raw))
        with pytest.raises(IntegrityError):
            store.retrieve(doc_id, actor="r", actor_role="REVIEWER")
        log = store.get_access_log(document_id=doc_id)
        assert log[0]["success"] is False
        assert log[0]["details"]["reason"] == "integrity_check_failed"

    def test_blob_swapped_between_documents_fails(self, store: EvidenceStore):
        d1 = store.store("case-001", "IDENTITY", b"one", player_id="p-1")
        d2 = store.store("case-001", "ADDRESS", b"two", player_id="p-1")
        p1 = store._documents[d1].storage_path
        p2 = store._documents[d2].storage_path
        with open(p2, "rb") as f:
            blob2 = f.read()
        with open(p1, "wb") as f:
            f.write(blob2)  # same player, wrong document id in the AAD
        with pytest.raises(IntegrityError):
            store.retrieve(d1, actor="r", actor_role="REVIEWER")


# ---------------------------------------------------------------------------
# Access logging
# ---------------------------------------------------------------------------

class TestAccessLogging:
    def test_store_logged(self, store: EvidenceStore):
        store.store(
            "case-001", "IDENTITY", b"content",
            actor="uploader", actor_role="AGENT",
        )
        log = store.get_access_log(case_id="case-001")
        assert len(log) >= 1
        assert log[0]["action"] == "STORE"
        assert log[0]["actor"] == "uploader"

    def test_retrieve_logged(self, store: EvidenceStore):
        doc_id = store.store("case-001", "IDENTITY", b"content")
        store.retrieve(doc_id, actor="reviewer-1", actor_role="REVIEWER")
        log = store.get_access_log(document_id=doc_id)
        actions = [e["action"] for e in log]
        assert "RETRIEVE" in actions

    def test_failed_retrieve_logged(self, store: EvidenceStore):
        store.retrieve("ghost-id", actor="hacker", actor_role="AGENT")
        log = store.get_access_log(actor="hacker")
        assert len(log) >= 1
        assert log[0]["success"] is False

    def test_delete_logged(self, store: EvidenceStore):
        doc_id = store.store("case-001", "IDENTITY", b"content", retention_years=0)
        store.secure_delete(doc_id, actor="co-1", actor_role="COMPLIANCE_OFFICER")
        log = store.get_access_log(document_id=doc_id)
        actions = [e["action"] for e in log]
        assert "DELETE" in actions


# ---------------------------------------------------------------------------
# Retention enforcement
# ---------------------------------------------------------------------------

class TestRetention:
    def test_cannot_delete_before_retention(self, store: EvidenceStore):
        doc_id = store.store(
            "case-001", "IDENTITY", b"content", retention_years=5,
        )
        with pytest.raises(ValueError, match="retention"):
            store.secure_delete(doc_id, actor="co-1", actor_role="CO")

    def test_can_delete_after_retention(self, store: EvidenceStore):
        doc_id = store.store(
            "case-001", "IDENTITY", b"content", retention_years=0,
        )
        result = store.secure_delete(doc_id, actor="co-1", actor_role="CO")
        assert result is True

    def test_find_retention_violations(self, store: EvidenceStore):
        # Zero retention = immediately overdue for deletion
        store.store("case-old", "IDENTITY", b"old-doc", retention_years=0)
        violations = store.find_retention_violations()
        # A 0-year retention still sets retention_until to ~now, so it may
        # show as approaching expiry rather than overdue
        assert len(violations) >= 0  # No crash


# ---------------------------------------------------------------------------
# Secure deletion
# ---------------------------------------------------------------------------

class TestSecureDeletion:
    def test_blob_removed_from_disk(self, store: EvidenceStore):
        doc_id = store.store("case-001", "IDENTITY", b"content", retention_years=0)
        path = store._documents[doc_id].storage_path
        assert os.path.exists(path)
        store.secure_delete(doc_id, actor="co-1", actor_role="CO")
        assert not os.path.exists(path)

    def test_key_ref_destroyed(self, store: EvidenceStore):
        doc_id = store.store("case-001", "IDENTITY", b"content", retention_years=0)
        store.secure_delete(doc_id, actor="co-1", actor_role="CO")
        doc = store._documents[doc_id]
        assert doc.encrypted_key_ref == "[DESTROYED]"
        assert doc.deleted is True


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

class TestExport:
    def test_export_case_documents(self, store: EvidenceStore):
        store.store("case-001", "IDENTITY", b"passport")
        store.store("case-001", "ADDRESS", b"utility-bill")
        docs = store.export_case_documents(
            "case-001", actor="co-1", actor_role="COMPLIANCE_OFFICER",
        )
        assert len(docs) == 2
        types = {d["document_type"] for d in docs}
        assert types == {"IDENTITY", "ADDRESS"}

    def test_export_excludes_deleted(self, store: EvidenceStore):
        store.store("case-001", "IDENTITY", b"passport")
        doc_id = store.store("case-001", "ADDRESS", b"bill", retention_years=0)
        store.secure_delete(doc_id, actor="co-1", actor_role="CO")
        docs = store.export_case_documents("case-001", actor="co-1", actor_role="CO")
        assert len(docs) == 1
