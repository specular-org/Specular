# Sourced by run_model_check.sh (PR #324 shared runner interface).
prepare_backend() {
    CHECKER_NAME=IronTLA
    if [ -n "${JSON_DUMPTRACE:-}" ]; then
        echo "Error: IronTLA does not support -j (-dumptrace); use --checker=tlc."
        return 1
    fi
    local args=()
    case "${SPECULAR_IRONTLA_GPU:-auto}" in
        on|1|true)   args+=(--gpu) ;;
        off|0|false) args+=(--no-gpu) ;;
        auto|"")     ;;
        *)
            echo "Error: SPECULAR_IRONTLA_GPU must be 'auto', 'on', or 'off' (got: '${SPECULAR_IRONTLA_GPU}')."
            return 1
            ;;
    esac
    if [ -n "${SPECULAR_IRONTLA_FLAGS:-}" ]; then
        # shellcheck disable=SC2206
        args+=(${SPECULAR_IRONTLA_FLAGS})
    fi
    if [ -n "${SPECULAR_IRONTLA_BIN:-}" ]; then
        if [ ! -f "$SPECULAR_IRONTLA_BIN" ] || [ ! -x "$SPECULAR_IRONTLA_BIN" ]; then
            echo "Error: SPECULAR_IRONTLA_BIN not executable: $SPECULAR_IRONTLA_BIN"
            return 1
        fi
        if [ "${CDOT_MODE:-false}" = true ]; then
            echo "Error: -A requires the TLC JVM. Use --checker=tlc."
            return 1
        fi
        MEMORY=${MEMORY:-1G}
        OFFHEAP_MEMORY=${OFFHEAP_MEMORY:-1G}
        CHECKPOINT_MINUTES=${CHECKPOINT_MINUTES:-0}
        if [ "${WORKERS:-auto}" = auto ]; then
            RESOLVED_WORKERS="$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN)"
            CHECKER_WORKERS="$RESOLVED_WORKERS"
        fi
        CHECKER_CMD=("$SPECULAR_IRONTLA_BIN" "${args[@]}")
    else
        prepare_native "${args[@]}" || return 1
    fi
    if [ "${CHECKPOINT_MINUTES:-0}" -gt 0 ] && [ "${SIMULATE_MODE:-false}" = false ]; then
        echo "Error: IronTLA does not support checkpointing (-k). Use -k 0."
        return 1
    fi
}
