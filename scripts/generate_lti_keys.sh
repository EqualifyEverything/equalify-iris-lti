#!/usr/bin/env bash
# Make the RSA key pair the connector signs its LTI deep linking responses
# with. Canvas reads the public key from /lti/jwks.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
KEYS_DIR="${KEYS_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)/keys}"
mkdir -p "$KEYS_DIR"

if [[ -f "$KEYS_DIR/lti_private.pem" ]]; then
    echo "A key pair already exists in $KEYS_DIR; not overwriting it." >&2
    echo "To replace it, move the old files out of the way first." >&2
    exit 1
fi

openssl genrsa -out "$KEYS_DIR/lti_private.pem" 2048
openssl rsa -in "$KEYS_DIR/lti_private.pem" -pubout -out "$KEYS_DIR/lti_public.pem"
chmod 600 "$KEYS_DIR/lti_private.pem"

echo "Generated:"
echo "  $KEYS_DIR/lti_private.pem"
echo "  $KEYS_DIR/lti_public.pem"
echo
echo "Set in .env:"
echo "  LTI_PRIVATE_KEY_PATH=/app/keys/lti_private.pem"
echo "  LTI_PUBLIC_KEY_PATH=/app/keys/lti_public.pem"
echo
echo "The container runs as user 10001, and only the file's owner can read the"
echo "private key. Give it to that user:"
echo "  sudo chown 10001:10001 $KEYS_DIR/lti_private.pem"
