#!/usr/bin/env bash
# Locate the code under test both in a source checkout and after installation
# (/usr/local/libexec/log-cleanup/tests).
TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$TEST_DIR/../libexec/images.sh" ]]; then
    TEST_LIBEXEC="$(cd "$TEST_DIR/../libexec" && pwd)"
    TEST_MAIN="$(cd "$TEST_DIR/.." && pwd)/bin/log-cleanup.sh"
else
    TEST_LIBEXEC="$(cd "$TEST_DIR/.." && pwd)"
    TEST_MAIN=/usr/local/bin/log-cleanup.sh
fi
export TEST_DIR TEST_LIBEXEC TEST_MAIN
