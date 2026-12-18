# Manyan accepts the shared TLC flags and reads CommunityModules as .tla files.
prepare_backend() {
    local modules="$RUNTIME_ROOT/lib/CommunityModules-deps.jar"
    CHECKER_NAME=Manyan
    # TLC always allows file IO.
    prepare_native -allow-io || return 1
    if [ "$CONTINUE_ON_ERROR" = true ] && [ "$CHECKPOINT_MINUTES" -gt 0 ] && [ "$SIMULATE_MODE" = false ]; then
        echo "Error: Manyan cannot combine -C with checkpointing. Use -k 0."
        return 1
    fi
    if [ -f "$modules" ]; then
        python3 -c 'import sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
z.extractall(sys.argv[2], [n for n in z.namelist() if "/" not in n and n.endswith(".tla")])' \
            "$modules" "$CONTROL_DIR/modules" || return 1
        CHECKER_CMD+=("-DTLA-Library=$CONTROL_DIR/modules")
    fi
}
