#!/usr/bin/env bash

# Use fixed tool directory to avoid re-downloading
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CUSTOM_TOOLDIR="${TOOLDIR:-}"
TOOLDIR="${TOOLDIR:-${SPECULAR_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}/lib}"
STATEDIR="$(mktemp -d)"
trap 'rm -rf "$STATEDIR"' EXIT

LOG_TO_FILE=false
PARALLEL=$(getconf _NPROCESSORS_ONLN || echo 1)

function show_usage {
    echo "usage: validate.sh [-p <parallel>] [-l] -s <spec> -c <config> <trace files>">&2
}

function install_tlaplus {
    # Do not change custom tools or install dependencies during an active run.
    if [[ -n "$CUSTOM_TOOLDIR" || -n "${SPECULAR_RUNTIME_LOCK_FD:-}" ]]; then
        if [[ ! -r "$TOOLDIR/tla2tools.jar" || ! -r "$TOOLDIR/CommunityModules-deps.jar" ]]; then
            echo "Missing TLA+ tools in $TOOLDIR. Check TOOLDIR or run specular setup --tools-only." >&2
            exit 1
        fi
        return
    fi
    if [[ "$TOOLDIR" == */specular_cli/_runtime/lib ]]; then
        echo "Run specular setup and set SPECULAR_ROOT to the displayed runtime directory." >&2
        exit 1
    fi
    "${SPECULAR_PYTHON:-python3}" -I "$SCRIPT_DIR/../infra/setup_jars.py" "$TOOLDIR" || exit 1
}

function colored_text {
    color=$1
    text=$2

    case $color in
        "red")
            echo $"\033[0;31m$text\033[0m"
        ;;

        "green")
            echo "\033[0;32m$text\033[0m"
        ;;

        *)
            echo text
        ;;
    esac
}

function validate {
    local id=${1}
    local trace=${2}
    local spec=${3}
    local config=${4}
    local tooldir=${5}
    local statedir=${6}
    local log_to_file=${7}
    local log=""

    if [ "${log_to_file}" = "true" ]; then
        log="$(dirname "${config}")/$(basename "${config%.*}").log"
        mkdir -p "$(dirname "${log}")"
    fi
    mkdir -p "${statedir}"

    local cmd
    if [ "${SPECULAR_TLC_BACKEND:-tlc}" = "irontla" ]; then
        cmd=("${SPECULAR_IRONTLA_BIN}" -config "${config}" "${spec}" -lncheck final -metadir "${statedir}")
    else
        cmd=(java -XX:+UseParallelGC -cp "${tooldir}/tla2tools.jar:${tooldir}/CommunityModules-deps.jar" tlc2.TLC -config "${config}" "${spec}" -lncheck final -metadir "${statedir}" -fpmem 0.9)
    fi

    set -o pipefail
    if [ "${log_to_file}" = "true" ]; then
        env JSON="${trace}" "${cmd[@]}" 2>&1 | tee "${log}" | sed -nuE "s/<<\"Progress %:\", ([0-9]{1,2})>>$/${id} \1/p"
        local tlc_status=${PIPESTATUS[0]}
    else
        env JSON="${trace}" "${cmd[@]}" 2>&1 | sed -nuE "s/<<\"Progress %:\", ([0-9]{1,2})>>$/${id} \1/p"
        local tlc_status=${PIPESTATUS[0]}
    fi

    if [ "${tlc_status}" -eq 0 ]; then
        echo "${id} 100"
    else
        echo "${id} -1"
    fi
}

function show_progress {
    p=0
    r=100
    total=${#trace_files[@]}
    pending=0
    running=0
    for i in ${!trace_files[@]}; do
        if [ "${result[$i]}" = "success" ] && [ "${printed[$i]}" = "" ]; then
            p=$((p+100))
            echo -e ${trace_files[$i]} "-" $(colored_text "green" "PASS") "\033[0K"
            printed[$i]="true"
        elif [ "${result[$i]}" = "fail" ] && [ "${printed[$i]}" = "" ]; then
            p=$((p+100))
            echo -e ${trace_files[$i]} "-" $(colored_text "red" "FAIL") "\033[0K"
            printed[$i]="true"
        elif [ "${result[$i]}" = "" ]; then
            p=$((p+progress[$i]))
            if [ $((progress[$i])) -gt 0 ]; then
                running=$((running+1))
            else 
                pending=$((pending+1))
            fi
        else 
            p=$((p+100))
        fi 
    done
    if [ $((running+pending)) -gt 0 ]; then 
        bar_len=$(($(tput cols) - 45))
        p=$((p/total))
        p_bar=$((p*bar_len/100))
        r_bar=$((bar_len-p_bar))
        completed=$(printf "%${p_bar}s" | tr " " "#")
        remaining=$(printf "%${r_bar}s" | tr " " ".")
        
        echo -ne "  [${completed}${remaining}] running: ${running} pending: $((pending)) progress: ${p}%\r"
    fi
}

while getopts :hls:c:p: flag
do
    case "${flag}" in
        s) SPEC=${OPTARG};;
        c) CONFIG=${OPTARG};;
        l) LOG_TO_FILE=true;;
        p) PARALLEL=${OPTARG};;
        h|*) show_usage; exit 1;; 
    esac
done

shift $(($OPTIND -1))
trace_files=("$@")
printed=()
progress=()
result=()

if [ ! "$SPEC" ] || [ ! "$CONFIG" ] || [ ! "$trace_files" ] 
then
    show_usage
    exit 1
fi

echo "spec: ${SPEC}"
echo "config: ${CONFIG}"

TLC_BACKEND="${SPECULAR_TLC_BACKEND:-tlc}"
if [ "$TLC_BACKEND" = "irontla" ]; then
    IRONTLA_BIN="${SPECULAR_IRONTLA_BIN:-}"
    if [ -z "$IRONTLA_BIN" ] && [ -x "${TOOLDIR}/irontla" ]; then
        IRONTLA_BIN="${TOOLDIR}/irontla"
    elif [ -z "$IRONTLA_BIN" ] && command -v irontla >/dev/null 2>&1; then
        IRONTLA_BIN="$(command -v irontla)"
    fi
    if [ -z "$IRONTLA_BIN" ] || [ ! -x "$IRONTLA_BIN" ]; then
        echo "Error: irontla binary not found. Install via scripts/tlc/install_irontla.sh or set SPECULAR_IRONTLA_BIN." >&2
        exit 1
    fi
    export SPECULAR_TLC_BACKEND="irontla"
    export SPECULAR_IRONTLA_BIN="$IRONTLA_BIN"
elif [ "$TLC_BACKEND" = "tlc" ]; then
    install_tlaplus
else
    echo "Error: SPECULAR_TLC_BACKEND must be 'tlc' or 'irontla' (got: '$TLC_BACKEND')." >&2
    exit 1
fi

total=${#trace_files[@]}
SECONDS=0

export -f validate
while read line; do
    tokens=(${line// / })
    id=${tokens[0]}
    p=${tokens[1]}
    progress[$id]=$p
    if [ "${p}" = 100 ] && [ "${result[$id]}" = "" ]; then
        result[$id]="success"
        show_progress
    elif [ "${p}" = -1 ] && [ "${result[$id]}" = "" ]; then
        result[$id]="fail"
        show_progress
    fi

    if [ "${SECONDS}" -ge 2 ]; then
        show_progress
        SECONDS=0
    fi    
done < \
<(for i in ${!trace_files[@]}; do 
    progress[$i]=0
    printf '%s\0%s\0' "$i" "${trace_files[$i]}"
done | \
xargs -0 -n 2 -P "$PARALLEL" bash -c 'validate "$6" "$7" "$1" "$2" "$3" "$4" "$5"' _ "$SPEC" "$CONFIG" "$TOOLDIR" "$STATEDIR" "$LOG_TO_FILE")


passed=0
for s in ${result[@]}; do
    if [ "$s" = "success" ]; then 
        passed=$((passed+1))
    fi
done

echo -e "$passed of $total trace(s) passed"

if [ $passed -lt $total ]; then 
    exit 1
fi
