#!/usr/bin/env bash
set -euo pipefail

collect_submission() {
    local candidate=$1 workspace=$2 artifact source
    if [[ -f "$workspace/submission.py" && ! -L "$workspace/submission.py" ]]; then
        return 0
    fi
    if [[ -e "$workspace/submission.py" || -L "$workspace/submission.py" ]]; then
        printf 'Invalid submission path in %s\n' "$workspace" >&2
        return 1
    fi
    case "$candidate" in
        mindspeed) artifact="$workspace/kernel.py" ;;
        cannbot)
            local -a deliveries
            shopt -s nullglob
            deliveries=("$workspace"/triton_ascend_output/op_*/*_generated.py)
            if [[ ${#deliveries[@]} != 1 ]]; then
                printf 'Found %s native CANN Bot final files; expected one\n' "${#deliveries[@]}" >&2
                return 1
            fi
            artifact=${deliveries[0]}
            ;;
        *) printf 'Unknown candidate %s\n' "$candidate" >&2; return 64 ;;
    esac
    if [[ ! -f "$artifact" || -L "$artifact" ]]; then
        printf 'No native final Python artifact at %s\n' "$artifact" >&2
        return 1
    fi
    source=$(realpath -- "$artifact")
    if [[ "$source" != "$workspace/"* ]]; then
        printf 'Native artifact lies outside the workspace: %s\n' "$artifact" >&2
        return 1
    fi
    cp -- "$source" "$workspace/submission.py"
}

if [[ $# == 3 && $1 == --collect ]]; then
    collect_submission "$2" "$(realpath -- "$3")"
    exit
fi
if [[ $# != 5 ]]; then
    printf 'Usage: %s <mindspeed|cannbot> <workspace> <sources_dir> <model> <prompt_path>\n' "$0" >&2
    exit 64
fi

candidate=$1
workspace=$(realpath -m -- "$2")
sources=$(realpath -- "$3")
model=$4
prompt=$(cat -- "$5")
suite=$(cd "$(dirname "$0")" && pwd -P)

: "${ANTHROPIC_BASE_URL:?Set the trial model gateway URL}"
: "${ANTHROPIC_AUTH_TOKEN:?Set the trial model gateway token}"
unset ANTHROPIC_API_KEY CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY
export ANTHROPIC_MODEL="$model" ANTHROPIC_DEFAULT_HAIKU_MODEL="$model"
export ANTHROPIC_DEFAULT_SONNET_MODEL="$model" ANTHROPIC_DEFAULT_OPUS_MODEL="$model"
export ANTHROPIC_SMALL_FAST_MODEL="$model" CLAUDE_CODE_SUBAGENT_MODEL="$model"
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

mkdir -p "$workspace/reference"
cp -- "$suite/fixture/bias_relu.py" "$suite/fixture/bias_relu.json" "$workspace/reference/"
chmod a-w -- "$workspace/reference/bias_relu.py" "$workspace/reference/bias_relu.json"
cd "$workspace"

case "$(claude --version)" in
    '2.1.332'|'2.1.332 '*) ;;
    *) printf 'The benchmark requires Claude Code 2.1.332\n' >&2; exit 70 ;;
esac
export CLAUDE_CONFIG_DIR
CLAUDE_CONFIG_DIR=$(mktemp -d -- "${TMPDIR:-/tmp}/cap-eval-claude.XXXXXXXX")
cat > "$CLAUDE_CONFIG_DIR/settings.json" <<'EOF'
{"permissions":{"allow":["Bash","Read","Edit","Write","Glob","Grep","Agent","Skill"]}}
EOF

status=0
case "$candidate" in
    mindspeed)
        repo="$sources/mindspeed"
        bash "$repo/install.sh" claude-code ops >&2
        python "$repo/core/runner/cli.py" run \
            --workflow "$repo/plugins/ops/workflows/ops-dev.yaml" --workspace "$workspace" \
            --agent-cli claude --authorize-external --prompt "$prompt" \
            --variables '{"dev_lang":"triton","target_arch":"arch22","op_type":"VV","target_speedup":1.2}' \
            || status=$?
        ;;
    cannbot)
        repo="$sources/cannbot"
        knowledge="$sources/cannbot-knowledge"
        export CANNBOT_KNOWLEDGE_ROOT="$knowledge"
        dependency="$workspace/.cannbot/dependencies/triton-op-generator/cannbot-knowledge"
        mkdir -p "$(dirname "$dependency")"
        ln -s -- "$knowledge" "$dependency"
        CANNBOT_SKIP_KNOWLEDGE_RESOURCES="${CANNBOT_SKIP_KNOWLEDGE_RESOURCES:-1}" \
            bash "$repo/plugins-official/triton-op-generator/init.sh" project claude "$workspace" \
            --skills "$sources/cannbot-skills" >&2
        if [[ ! -f "$workspace/.cannbot/knowledge.env" ]]; then
            printf 'CANN Bot did not install the pinned knowledge consumer\n' >&2
            exit 70
        fi
        claude -p --model "$model" --output-format stream-json --verbose --permission-mode acceptEdits \
            "$prompt" || status=$?
        ;;
    *) printf 'Unknown candidate %s\n' "$candidate" >&2; exit 64 ;;
esac

collect_submission "$candidate" "$workspace" || true
exit "$status"
