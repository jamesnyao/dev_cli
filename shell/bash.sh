# Sourced by ~/.bashrc.
case $- in
    *i*) ;;
    *) return ;;
esac
# Login profiles may source ~/.bashrc more than once.
[[ -n "$_dev_cli_bash_loaded" ]] && return
_dev_cli_bash_loaded=1

export platform="$(uname | tr '[:upper:]' '[:lower:]')"
if [[ -z "${_dev_cli_root:-}" ]]; then
    _dev_cli_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" || return
fi
export PATH="$_dev_cli_root:$HOME/.local/bin:$PATH"
case "$platform" in
    mingw*|msys*|cygwin*)
        _dev_cli() {
            "$_dev_cli_root/dev.cmd" "$@"
        }
        ;;
    *)
        _dev_cli() {
            "$_dev_cli_root/dev" "$@"
        }
        ;;
esac
source "$_dev_cli_root/shell/context.sh" || return
# `dev set <name>` prints shell code that must run in this shell.
dev() {
    if [[ "$1" == set && $# -ge 2 && "$2" != -* ]]; then
        local dev_script
        dev_script="$(_dev_cli "$@" --shell bash)" || return
        eval "$dev_script"
    else
        _dev_cli "$@"
    fi
}
export DEVCONFIG="${DEVCONFIG:-example-machine}"

# Startup answers from `dev` are cached per DEVCONFIG until a config file
# changes, so warm shells start without launching Python. Hooks can use it too.
dev_cached() {
    if (( _dev_contextual )) || [[ -n "${DEV_CONFIG_OVERRIDE:-}" || "$PWD" != "$_dev_startup_dir" ]]; then
        dev "$@"
        return
    fi
    local key="${_dev_cli_root}_${DEVCONFIG}_$*"
    local cache="$HOME/.dev_temp/dev_cli/profile-cache/${key//[^A-Za-z0-9._-]/_}"
    # Git Bash can create paths that native Windows tools cannot remove.
    if (( ${#cache} >= 240 || ${#key} >= 240 )); then
        local digest
        if ! digest="$(printf '%s' "$key" | sha256sum 2>/dev/null)" || [[ ! "$digest" =~ ^[a-f0-9]{64} ]]; then
            dev "$@"
            return
        fi
        cache="${cache%/*}/${digest:0:64}"
    fi
    if [[ -f "$cache" && ! "$_dev_private_root/dev_config.json" -nt "$cache"
          && ! "$_dev_cli_root/dev_config.json" -nt "$cache" ]]; then
        printf '%s\n' "$(<"$cache")"
        return
    fi
    local value
    value="$(dev "$@")" || return
    mkdir -p "${cache%/*}" && printf '%s\n' "$value" > "$cache"
    printf '%s\n' "$value"
}
_dev_python_dir() {
    local dir
    dir="$(dev_cached python path)" || return
    case "$platform" in
        mingw*|msys*|cygwin*) dir="$(cygpath -u "$dir")" ;;
    esac
    printf '%s\n' "$dir"
}
dev_python="$(_dev_python_dir)" || return
if [[ ! -d "$dev_python" ]]; then
    # A cached path from a removed Python install; refresh every cached answer.
    rm -rf "$HOME/.dev_temp/dev_cli/profile-cache"
    dev_python="$(_dev_python_dir)" || return
fi
export PATH="$dev_python:$PATH"
unset dev_python
unset -f _dev_python_dir
DEV="$(dev_cached repo root)" || return
export DEV
if [[ -z "$DEV_PROMPT_USER" ]]; then
    DEV_PROMPT_USER="$(dev_cached config get identity.username)" || return
    export DEV_PROMPT_USER="${DEV_PROMPT_USER:-${USERNAME:-$USER}}"
fi
# Skills and instructions in the default AI profile load in every Copilot session;
# `ai --profile <name>` replaces them for that launch.
if [[ -d "$_dev_private_root/dev_ai/default" ]]; then
    COPILOT_SKILLS_DIRS="$_dev_private_root/dev_ai/default/skills"
    COPILOT_CUSTOM_INSTRUCTIONS_DIRS="$_dev_private_root/dev_ai/default"
    case "$platform" in
        mingw*|msys*|cygwin*)
            COPILOT_SKILLS_DIRS="$(cygpath -w "$COPILOT_SKILLS_DIRS")" || return
            COPILOT_CUSTOM_INSTRUCTIONS_DIRS="$(cygpath -w "$COPILOT_CUSTOM_INSTRUCTIONS_DIRS")" || return
            ;;
    esac
    export COPILOT_SKILLS_DIRS COPILOT_CUSTOM_INSTRUCTIONS_DIRS
fi

if command -v zoxide >/dev/null 2>&1; then
    _dev_zoxide_init="$(zoxide init --cmd cd bash)" || return
    # zoxide 0.10.0 quotes pwd literally in its Windows Bash hook.
    _dev_zoxide_init="${_dev_zoxide_init//'"\builtin pwd -L"'/'"$(\builtin pwd -L)"'}"
    _dev_zoxide_init="${_dev_zoxide_init//'"\builtin pwd -P"'/'"$(\builtin pwd -P)"'}"
    eval "$_dev_zoxide_init" || return
    unset _dev_zoxide_init
fi

_dev_prompt()
{
    local last_status=$?
    _dev_prompt_path="$PWD"
    case "$platform" in
        mingw*|msys*|cygwin*)
            _dev_prompt_path="$(cygpath -m "$PWD")" || return
            _dev_prompt_path="${_dev_prompt_path#?:/}"
            _dev_prompt_path="${_dev_prompt_path:-/}"
            ;;
    esac
    _dev_prompt_branch="$(git symbolic-ref --quiet --short HEAD 2>/dev/null)"
    # Expand data after Bash decodes prompt escapes, keeping paths and branch names literal.
    PS1='\[\e[32m\]${DEV_PROMPT_USER:-\u}@${DEV_PROMPT_HOST:-\h}\[\e[0m\] \[\e[96m\]${_dev_prompt_path}\[\e[0m\]'
    if [[ -n "$_dev_prompt_branch" ]]; then
        PS1+=' \[\e[33m\](${_dev_prompt_branch})\[\e[0m\]'
    fi
    if (( last_status == 0 )); then
        PS1+=' \[\e[0m\]$ '
    else
        PS1+=' \[\e[31m\]$ \[\e[0m\]'
    fi
    return "$last_status"
}

if [[ "$(declare -p PROMPT_COMMAND 2>/dev/null)" == "declare -a"* ]]; then
    PROMPT_COMMAND=(_dev_prompt "${PROMPT_COMMAND[@]}")
else
    PROMPT_COMMAND="_dev_prompt${PROMPT_COMMAND:+; $PROMPT_COMMAND}"
fi

if [[ -z ${BLE_VERSION-} && ${BASH_VERSINFO[0]} -ge 4
      && -t 0 && -t 1 && -t 2 && ${TERM:-dumb} != dumb
      && -f "$HOME/.local/share/blesh/ble.sh" ]]; then
    export USER="${USER:-${USERNAME:-$(id -un)}}"
    source -- "$HOME/.local/share/blesh/ble.sh" --attach=none \
        --rcfile "$_dev_cli_root/shell/blerc.sh" || return
fi

if [[ "$platform" == mingw* || "$platform" == msys* || "$platform" == cygwin* ]]; then
    dev_hook="$_dev_private_root/dev_env/env_windows.sh"
elif [[ "$platform" == "darwin" ]]; then
    dev_hook="$_dev_private_root/dev_env/env_mac.sh"
else
    dev_hook="$_dev_private_root/dev_env/env_linux.sh"
fi
if [[ -f "$dev_hook" ]]; then
    source "$dev_hook" || return
fi
if [[ "$PWD" -ef "$HOME" ]]; then
    builtin cd -- "$DEV" || return
fi
if [[ ${BLE_VERSION-} && -t 0 && -t 1 && -t 2 && ${TERM:-dumb} != dumb ]]; then
    ble-attach
fi
