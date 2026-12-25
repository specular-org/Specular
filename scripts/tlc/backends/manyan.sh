prepare_backend() {
    local modules="$RUNTIME_ROOT/lib/CommunityModules-deps.jar"
    CHECKER_NAME=Manyan
    prepare_native -allow-io || return 1
    if [ "$CONTINUE_ON_ERROR" = true ] && [ "$CHECKPOINT_MINUTES" -gt 0 ] && [ "$SIMULATE_MODE" = false ]; then
        echo "Error: Manyan cannot combine -C with checkpointing. Use -k 0."
        return 1
    fi
    if [ -f "$modules" ]; then
        CHECKER_CMD+=("-DTLA-Library=$modules")
    fi
    # Manyan enforces both limits itself: it exits 124 at the time limit and 125 at the
    # memory limit, with its counts so far. The reservation (-m plus -M) is the memory
    # limit. The watchdog stays as a backstop, after Manyan has had time to report.
    local bytes
    bytes="$("${SPECULAR_PYTHON:-python3}" -c '
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("tlc_resources", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules["tlc_resources"] = module
spec.loader.exec_module(module)
print(sum(module.parse_memory_size(value) for value in sys.argv[2:]))
' "$RESOURCE_GUARD" "$MEMORY" "$OFFHEAP_MEMORY")" || return 1
    CHECKER_CMD+=(-memory "$bytes")
    if [ "$TIMEOUT_MINUTES" -gt 0 ]; then
        CHECKER_CMD+=(-timeout "$((TIMEOUT_MINUTES * 60))")
        WATCHDOG_GRACE_SECONDS=30
    fi
}
