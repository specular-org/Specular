#!/usr/bin/env bash
exec bash "$(dirname "${BASH_SOURCE[0]}")/wait_for_pid.sh" "$@"
