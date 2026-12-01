#!/usr/bin/env bash
set -eo pipefail

action=$1
root=$2
trial=$3
device=$4
shift 4

if [[ ! "$trial" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}-[0-9a-f]{16}$ ]]; then
    echo 'Invalid A2 trial name' >&2
    exit 70
fi

job="$root/trials/$trial"
suite="$root/payload/benchmarks/a2"

if [[ "$action" == prepare ]]; then
    umask 077
    mkdir -p "$root/trials"
    mkdir "$job"
    mkdir "$job/workspace" "$job/delivery" "$job/home" "$job/tmp"
    exit
fi

if [[ "$action" == docker-candidate || "$action" == docker-verify ]]; then
    # Keep the controller available to report a broken training venv as an infrastructure error.
    for controller in /usr/bin/python3 "$root/venv/bin/python"; do
        if [[ -x "$controller" ]] && "$controller" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
            exec "$controller" -I "$root/payload/scripts/a2_container.py" "${action#docker-}" "$root" "$trial" "$device" "$@"
        fi
    done
    message="A2 host controller requires Python 3.9 or newer"
    echo "$message" >&2
    if [[ "$action" == docker-candidate ]]; then
        printf '{"status":"failed","reason":"%s"}\n' "$message" > "$job/candidate-runtime.json"
        exit 70
    fi
    printf '{"status":"failed","reason":"%s"}\n' "$message" > "$job/precision.runtime.json"
    printf '{"verdict":"infra_error","reason":"%s"}\n' "$message" > "$job/precision.json"
    exit 2
fi

if [[ ! -x "$root/venv/bin/python" || ! -d "$suite" ]]; then
    echo 'The A2 runtime or suite has not been staged' >&2
    exit 70
fi
source "${CAP_EVAL_CANN_ENV:-/usr/local/Ascend/cann/set_env.sh}"
export PATH="$root/venv/bin:$root/node-tools/node_modules/.bin:$root/node/bin:$root/bin:$PATH"
if [[ -d "$root/native-tools/usr/lib/git-core" ]]; then
    export GIT_EXEC_PATH="$root/native-tools/usr/lib/git-core"
fi
if [[ -d "$root/host-libs" ]]; then
    export LD_LIBRARY_PATH="$root/host-libs:${LD_LIBRARY_PATH:-}"
fi
export ASCEND_RT_VISIBLE_DEVICES="$device" HOME="$job/home" TMPDIR="$job/tmp"
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TRITON_CACHE_DIR="$job/triton-cache"
unset PYTHONPATH TRITON_INTERPRET
cd "$job"

configure_gateway() {
    local port=$1
    if [[ "$port" == 0 ]]; then
        return 0
    fi
    IFS= read -r ANTHROPIC_AUTH_TOKEN || return 70
    unset ANTHROPIC_API_KEY CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY
    export ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL="http://127.0.0.1:$port"
}

case "$action" in
    candidate)
        candidate=$1 model=$2 gateway_port=$3 duration=$4
        configure_gateway "$gateway_port"
        timeout -k 8s "${duration}s" bash "$suite/workflow.sh" \
            "$candidate" "$job/workspace" "$root/sources" "$model" "$job/prompt.md"
        ;;
    agent-cli)
        gateway_port=$1 duration=$2
        shift 2
        if [[ $# == 0 ]] || ! command -v -- "$1" >/dev/null; then
            echo 'The configured agent executable is unavailable on A2' >&2
            exit 70
        fi
        configure_gateway "$gateway_port"
        mkdir -p "$job/workspace/reference"
        cp -- "$suite/fixture/bias_relu.py" "$suite/fixture/bias_relu.json" "$job/workspace/reference/"
        chmod a-w -- "$job/workspace/reference/bias_relu.py" "$job/workspace/reference/bias_relu.json"
        cd "$job/workspace"
        timeout -k 8s "${duration}s" "$@" < "$job/prompt.md"
        ;;
    verify) echo 'A2 verification requires docker-verify and the frozen image ID' >&2; exit 70 ;;
    *) echo "Invalid A2 action: $action" >&2; exit 70 ;;
esac
