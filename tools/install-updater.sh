#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail
[[ "$(id -u)" == 0 ]] || { echo "Use sudo from a reviewed checkout"; exit 1; }
cd "$(dirname "$0")/.."
target=/usr/local/libexec/yohaku
install -d -m 0755 "$target" /usr/local/bin
for name in yohaku-update.py update-container.sh verify-module-signature.py upstream.py; do
    install -m 0644 "tools/$name" "$target/$name"
done
install -m 0644 sources.lock.json "$target/sources.lock.json"
cat > /usr/local/bin/yohaku-update <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
exec /usr/bin/python3 /usr/local/libexec/yohaku/yohaku-update.py "$@"
WRAPPER
chmod 0755 /usr/local/bin/yohaku-update
echo "Installed updater. No kernel, driver, boot parameter or deployment was changed."
