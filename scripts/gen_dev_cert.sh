#!/usr/bin/env bash
# Generate a self-signed, localhost-only TLS certificate for local
# development/testing of the Flow Gateway (Slice 1).
#
# Behavioral source: docs/behavioral_spec.txt section 6, Slice 1 —
# "самоподписанный или локально выпущенный сертификат для разработки
# допустим". This script is NOT a production certificate issuance path:
# production deployment must supply a certificate from a real CA or run
# behind an external TLS-terminating reverse proxy (spec section 4, F6).
#
# The generated private key is written with mode 600 and both files are
# placed under a git-ignored directory; neither is ever committed.
set -euo pipefail

OUT_DIR="${1:-./dev-certs}"
mkdir -p "${OUT_DIR}"

CERT_FILE="${OUT_DIR}/localhost.crt"
KEY_FILE="${OUT_DIR}/localhost.key"

openssl req -x509 -newkey rsa:2048 -sha256 -days 7 -nodes \
  -keyout "${KEY_FILE}" \
  -out "${CERT_FILE}" \
  -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"

chmod 600 "${KEY_FILE}"
chmod 644 "${CERT_FILE}"

echo "Generated dev-only self-signed cert:"
echo "  cert: ${CERT_FILE}"
echo "  key:  ${KEY_FILE}"
