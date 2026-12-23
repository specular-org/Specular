#!/usr/bin/env bash
exec bash "$(dirname "${BASH_SOURCE[0]}")/../tlc/run_model_check.sh" "$@"
