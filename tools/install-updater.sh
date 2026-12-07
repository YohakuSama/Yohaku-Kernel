#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail
[[ "$(id -u)" == 0 ]] || { echo "Use sudo from a reviewed checkout"; exit 1; }
cd "$(dirname "$0")/.."
target=/usr/local/libexec/yohaku
install -d -m 0755 "$target" /usr/local/bin
for name in yohaku-update.py update-container.sh verify-module-signature.py sign_payloads.py nvidia_repo.py upstream.py pgo-collect.py; do
    install -m 0644 "tools/$name" "$target/$name"
done
install -m 0644 sources.lock.json "$target/sources.lock.json"
cat > /usr/local/bin/yohaku-update <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
exec /usr/bin/python3 /usr/local/libexec/yohaku/yohaku-update.py "$@"
WRAPPER
cat > /usr/local/bin/yohaku-pgo-collect <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
exec /usr/bin/python3 /usr/local/libexec/yohaku/pgo-collect.py "$@"
WRAPPER
chmod 0755 /usr/local/bin/yohaku-update /usr/local/bin/yohaku-pgo-collect
echo "Installed updater and PGO collector. No kernel, driver, boot parameter or deployment was changed."
