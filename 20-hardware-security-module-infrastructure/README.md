<div align="center">

<a href="../README.md"><img src="../assets/covers/volume-03.jpg" alt="Volume 3" width="150" /></a>

# Chapter 20: Hardware Security Module Infrastructure

**📙 Part of Volume 3 — Security Engineering and Runtime Defense** · €84.90

[The Backend of Luck](../README.md) · [Buy this volume on Amazon](https://www.amazon.com/dp/B0GZCRSTMH) · [PDF and EPUB](https://leanpub.com/the-backend-of-luck) · [Chapter map](../README.md#chapter-map)

</div>

---

> Companion code for Chapter 20 of *The Backend of Luck*. The chapter itself
> explains the why and the trade-offs; the files here are what you run.
> Example operator throughout the series is the fictional **AcmeToCasino**.

---

> YubiHSM 2 FIPS key management, disk/database encryption, mTLS certificate automation, and HSM-backed API gateway for iGaming.

## Architecture diagram

<div align="center">
<a href="https://thebackendofluck.com/architecture/ch20-hsm-openbao-key-hierarchy.html"><img src="https://raw.githubusercontent.com/thebackendofluck/book/main/assets/architecture/ch20-hsm-openbao-key-hierarchy.png" alt="HSM root of trust and OpenBao key hierarchy" width="100%" /></a>

<sub><em>HSM root of trust and OpenBao key hierarchy. <a href="https://thebackendofluck.com/architecture/ch20-hsm-openbao-key-hierarchy.html">Open the interactive version</a>: pan, zoom, guided views, light/dark theme, export.</em></sub>
</div>


## Overview

Complete HSM infrastructure for regulated iGaming: LUKS disk encryption with HSM-wrapped keys, PostgreSQL TDE via OpenBao Transit, Docker container encryption, network mTLS setup with WireGuard, and compliance report generation. The chapter includes live validation results against a YubiHSM 2 FIPS (serial 36470346, firmware 2.4.1).

## Contents

- `hsm_setup.py` — YubiHSM 2 FIPS initialisation: key generation, domain configuration, audit log setup
- `disk-encryption.sh` / `get-volume-key.sh` / `get_luks_key.py` — LUKS AES-XTS-512 disk encryption with HSM key wrapping
- `mariadb_tde.sh` / `postgre_tde.sh` / `postgres_key_fetch.sh` / `check_tde_rotation.sh` — Database TDE using OpenBao Transit engine
- `docker_encrypted_storage.sh` — Encrypted overlay storage for Docker containers
- `api_gateway.py` / `api_gateway_firewall.sh` — HSM-backed API gateway with mTLS enforcement
- `network_mtls_setup.sh` / `network_wireguard_setup.sh` / `generate_mtls_certs.sh` — Network mTLS and WireGuard mesh setup
- `sed_ssd_setup.py` / `sed_ssd_management.sh` / `sed_ssd_monitoring.sh` — Self-Encrypting Drive management
- `password_security.py` / `password_vault.py` — HSM-derived password hashing and vault integration
- `aws_nitro_enclave.sh` / `aws-cloudhsm/` — AWS Nitro Enclave and CloudHSM configurations
- `generate_compliance_report.sh` — Automated GLI-19 / PCI-DSS compliance report generation
- `ansible/` — Ansible playbooks for HSM provisioning across fleet
- `rust-hsm-platform/` — Rust HSM abstraction library
- `monitor_certs.sh` / `monitor_tde_performance.sh` / `monitoring_dashboard.sh` — Operational monitoring
- `Makefile` — Test runner: `make test`, `make test-security`, `make security-scan`

## Technology Stack

- **Languages:** Python 3.11+, Bash, Rust, Ansible YAML
- **HSM:** YubiHSM 2 FIPS, AWS CloudHSM, AWS Nitro Enclaves
- **Secrets:** OpenBao (HashiCorp Vault fork) 2.5.2
- **Encryption:** LUKS2 (AES-XTS-512), PostgreSQL TDE (pg_tde), MariaDB TDE
- **Infrastructure:** Docker, Ansible

## Prerequisites

- `yubihsm-connector` running on `localhost:12345`
- OpenBao 2.5.2 with Transit secrets engine enabled
- `yubihsm-shell`, `cryptsetup`, `ansible` installed
- Python deps: `pip install -r requirements.txt`
- `VAULT_ADDR`, `VAULT_TOKEN` environment variables

## How to Run

```bash
# Install Python dependencies
pip install -r requirements.txt

# Initialise YubiHSM 2
python hsm_setup.py --init

# Run full test suite against connected HSM
make test

# Generate compliance report
bash generate_compliance_report.sh
```

## Security Notes

All scripts assume the YubiHSM 2 connector is accessible only on localhost. Never expose port 12345 externally. Key ceremonies for master key generation should follow the `ansible/` playbook with a quorum of operators present. TRNG entropy quality must score ≥ 7.99 bits/byte (test included in `make test-security`).

## Post-quantum readiness

Recorded traffic can be decrypted later by a quantum computer (harvest now, decrypt later), so key exchange is the urgent part. Signatures matter later. NIST IR 8547 deprecates RSA, ECDSA, ECDH and EdDSA after 2030 and disallows them after 2035. CNSA 2.0 sets 2030 to 2033 as exclusive-use dates for most categories.

What changed here:

- Postgres client TLS in `rust-hsm-platform/` prefers the hybrid group X25519MLKEM768 (rustls with aws-lc-rs).
- `network_mtls_setup.sh` configures nginx for TLS 1.3 with `ssl_ecdh_curve X25519MLKEM768:X25519:prime256v1`. The hybrid group is only included when the nginx image reports OpenSSL 3.5 or newer, because older builds refuse an unknown group name. Set `NGINX_TLS_GROUPS` to override. The made-up `-SHA512` GCM suites were removed.
- New RSA keys and certificates default to 3072 bits (the NIST 128-bit floor) in the mTLS scripts, the API gateway and the YubiHSM key hierarchy (`ALGORITHM.RSA_3072`).
- `api_gateway.py` logs the OpenSSL version at startup and warns below 3.5. Hybrid key exchange there needs Python linked to OpenSSL 3.5 or newer. Python 3.15 adds `SSLContext.set_groups()`, but uvicorn does not expose it yet.

Not possible yet:

- The YubiHSM 2 has no ML-KEM or ML-DSA firmware (FIPS 140-3 cert #5302 lists no PQC), so HSM-held signing keys stay RSA or ECDSA. AWS CloudHSM ML-DSA is preview only.
- AES-256 key wrapping and the HMAC-SHA256 audit chain are already quantum-safe.

To verify a listener (needs OpenSSL 3.5+ on the client):

```bash
openssl s_client -groups X25519MLKEM768 -connect host:port </dev/null 2>&1 | grep -i "negotiated\|group"
```

Look for `Negotiated TLS1.3 group: X25519MLKEM768`. If the server lacks support, the handshake fails or falls back, depending on the groups you offer.

## Related

- See Chapter 20 in the book for HSM key hierarchy design and GLI-19 compliance validation.
- [The Backend of Luck →](https://thebackendofluck.com)

---

<sub>© Backend of Luck — Volume 2 · last updated 2026-04-16.</sub>
