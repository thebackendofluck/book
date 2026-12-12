-- Record which signature algorithm produced each stored HSM signature, so a
-- later move to a post-quantum or hybrid scheme can be verified per row.
ALTER TABLE audit_checkpoints
    ADD COLUMN IF NOT EXISTS alg TEXT NOT NULL DEFAULT 'ecdsa-p256-sha256';
