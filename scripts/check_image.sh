#!/bin/sh
# Fail when the built image holds a test double or a test tree.
# Usage: scripts/check_image.sh <image>
#
# Scope: our own application tree (/app and the installed quantdesk_options_clone package) is checked for any file or
# directory named tests, and for any file named *fake*, *stub*, *shadow* or *sim* (case-insensitive). Third-party
# packages in /opt/venv are checked for a `tests` directory at any depth (the Dockerfile strips them); their other
# file names are not ours to choose and are not checked.
set -eu
image="$1"
fail=0
run() { docker run --rm --entrypoint sh "$image" -c "$1"; }

hits=$(run "find /app -iname 'tests' -o -iname '*fake*' -o -iname '*stub*' -o -iname '*shadow*' -o -iname '*sim*' 2>/dev/null" || true)
if [ -n "$hits" ]; then echo "image check: names found under /app:"; echo "$hits"; fail=1; fi

pkg=$(run "python -c 'import quantdesk_options_clone,os;print(os.path.dirname(quantdesk_options_clone.__file__))'")
hits=$(run "find '$pkg' -iname 'tests' -o -iname '*fake*' -o -iname '*stub*' -o -iname '*shadow*' -o -iname '*sim*' 2>/dev/null" || true)
if [ -n "$hits" ]; then echo "image check: names found in the package:"; echo "$hits"; fail=1; fi

hits=$(run "find /opt/venv -type d -iname 'tests' 2>/dev/null" || true)
if [ -n "$hits" ]; then echo "image check: tests directories in the virtualenv:"; echo "$hits"; fail=1; fi

if [ "$fail" -ne 0 ]; then exit 1; fi
echo "image check: ok"
