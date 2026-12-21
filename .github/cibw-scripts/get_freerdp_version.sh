#!/usr/bin/env bash
# Use the release the committed bindings were generated from. Keep the
# existing ref override for local builds against another checkout.
set -euo pipefail
echo "${PYFREERDP_FREERDP_REF:-3.35.0}"
