# Generic zsh environment. Sourced from ~/.zshrc (written by `dev init`).
# Work-specific setup (enlistment PATHs, internal tools, custom prompt
# theme) lives in a private hook sourced at the very end, if present.

export platform=$(uname | tr '[:upper:]' '[:lower:]')

# Detect WSL and set a display name for the prompt
if [[ "$platform" == "linux" ]] && grep -qi microsoft /proc/version 2>/dev/null; then
  export ZSH_THEME_PLATFORM="wsl"
else
  export ZSH_THEME_PLATFORM="$platform"
fi

export ZSH="$HOME/.oh-my-zsh"
ZSH_THEME="${DEV_ZSH_THEME_NAME:-robbyrussell}"

zstyle ':omz:update' mode auto
DISABLE_AUTO_TITLE="true"

plugins=(git zsh-autosuggestions colored-man-pages colorize)
if [[ "$platform" == "darwin" ]]; then
  plugins+=(brew)
fi

[[ -f "$ZSH/oh-my-zsh.sh" ]] && source "$ZSH/oh-my-zsh.sh"

# Linux-specific PATH
if [[ "$platform" == "linux" ]]; then
  PATH="$HOME/.local/bin:/usr/local/go/bin:$PATH"
fi

# Dev CLI
if [[ -z "${_dev_cli_root:-}" ]]; then
  _dev_cli_root="${${(%):-%N}:A:h:h}"
fi
export PATH="$_dev_cli_root:$HOME/.local/bin:$PATH"
_dev_cli() {
  "$_dev_cli_root/dev" "$@"
}
source "$_dev_cli_root/shell/context.sh" || return
# `dev set <name>` prints shell code that must run in this shell.
dev() {
  if [[ "$1" == set && $# -ge 2 && "$2" != -* ]]; then
    local dev_script
    dev_script="$(_dev_cli "$@" --shell zsh)" || return
    eval "$dev_script"
  else
    _dev_cli "$@"
  fi
}
dev_python="$(dev python path)" || return
export PATH="$dev_python:$PATH"
unset dev_python
export DEVCONFIG="${DEVCONFIG:-example-machine}"
DEV="$(dev repo root)" || return
export DEV
if [[ -z "$DEV_PROMPT_USER" ]]; then
  DEV_PROMPT_USER="$(dev config get identity.username)" || return
  export DEV_PROMPT_USER="${DEV_PROMPT_USER:-${USERNAME:-$USER}}"
fi
# Skills and instructions in the default AI profile load in every Copilot session;
# `ai --profile <name>` replaces them for that launch.
if [[ -d "$_dev_private_root/dev_ai/default" ]]; then
  export COPILOT_SKILLS_DIRS="$_dev_private_root/dev_ai/default/skills"
  export COPILOT_CUSTOM_INSTRUCTIONS_DIRS="$_dev_private_root/dev_ai/default"
fi

# zoxide (replaces cd)
if command -v zoxide &>/dev/null; then
  eval "$(zoxide init --cmd cd zsh)"
elif [[ "$platform" == "linux" ]]; then
  curl -sSfL https://raw.githubusercontent.com/ajeetdsouza/zoxide/main/install.sh | sh
  eval "$(zoxide init --cmd cd zsh)"
fi

# fzf (fuzzy matching)
if [[ "$platform" == "linux" ]]; then
  PATH="$HOME/.fzf/bin/:$PATH"
  if ! command -v fzf &>/dev/null; then
    git clone --depth 1 https://github.com/junegunn/fzf.git ~/.fzf
    ~/.fzf/install
  fi
fi
[ -f ~/.fzf.zsh ] && source ~/.fzf.zsh
command -v fzf &>/dev/null && source <(fzf --zsh) 2>/dev/null

[[ -n "$DEV" ]] && cd "$DEV"

# Private, work-specific setup -- runs last so it can override anything above.
if [[ "$platform" == "darwin" ]]; then
  dev_hook="$_dev_private_root/dev_env/env_mac.sh"
else
  dev_hook="$_dev_private_root/dev_env/env_linux.sh"
fi
if [[ -f "$dev_hook" ]]; then
  source "$dev_hook"
fi
