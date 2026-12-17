#!/usr/bin/env bash

# Specular setup script (agent skills + MCP tools + TLA+ jars)

set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  specular setup

Install Specular's TLA+ tools, Python environments, agent skills, and MCP integrations.

This interactive command may download dependencies, build local tools, and
update agent configuration.

Options:
  -h, --help  Show this help and exit
EOF
}

if (( $# == 0 )); then
  :
elif (( $# == 1 )) && [[ "$1" == "-h" || "$1" == "--help" ]]; then
  usage
  exit 0
else
  unexpected="$1"
  if [[ "$unexpected" == "-h" || "$unexpected" == "--help" ]]; then
    unexpected="$2"
  fi
  printf "specular setup: unexpected argument '%s'\n\n" "$unexpected" >&2
  usage >&2
  exit 2
fi

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'
SKILL_SETUP_INCOMPLETE=false

print_status() {
  echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
  echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_warning() {
  echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_error() {
  echo -e "${RED}[ERROR]${NC} $1"
}

command_exists() {
  command -v "$1" >/dev/null 2>&1
}

# Input ended before a question was answered, e.g. a script piped too few
# answers. Stop setup instead of asking again forever. Inside $(...), this ends
# the subshell, and set -e in the caller then ends setup.
input_ended() {
  print_error "Input ended before an answer to: $1" >&2
  exit 1
}

# Prompt user with a yes/no question. Returns 0 for yes, 1 for no.
ask_yn() {
  local prompt="$1"
  local answer
  while true; do
    if ! read -rp "$(echo -e "${BLUE}[?]${NC} ${prompt} (y/n): ")" answer && [[ -z "$answer" ]]; then
      input_ended "$prompt"
    fi
    case "$answer" in
      [Yy]|[Yy][Ee][Ss]) return 0 ;;
      [Nn]|[Nn][Oo]) return 1 ;;
      *) echo "  Please answer y or n." ;;
    esac
  done
}

# Prompt user to choose global or local install. Prints "global" or "local".
ask_scope() {
  local question="Install $1 skills globally (all projects) or locally (this Specular checkout only)?"
  local answer
  while true; do
    if ! read -rp "$(echo -e "${BLUE}[?]${NC} ${question} (global/local): ")" answer && [[ -z "$answer" ]]; then
      input_ended "$question"
    fi
    case "$answer" in
      [Gg]|[Gg][Ll][Oo][Bb][Aa][Ll]) echo "global"; return 0 ;;
      [Ll]|[Ll][Oo][Cc][Aa][Ll]) echo "local"; return 0 ;;
      *) echo "  Please answer global or local." >&2 ;;
    esac
  done
}

ask_codex_install() {
  local answer
  echo "  y: install skills and register MCP servers separately." >&2
  echo "  plugin: bundle skills and MCP tools as specular-codex@specular for cleaner namespacing and easier removal." >&2
  echo "          Codex installs plugins for the current profile, making them available across projects." >&2
  echo "          Rerun specular setup and choose plugin again to update it." >&2
  while true; do
    if ! read -rp "$(echo -e "${BLUE}[?]${NC} Install Specular for Codex? (y/n/plugin): ")" answer && [[ -z "$answer" ]]; then
      input_ended "Install Specular for Codex?"
    fi
    case "$answer" in
      [Yy]|[Yy][Ee][Ss]) echo "separate"; return 0 ;;
      [Nn]|[Nn][Oo]) echo "skip"; return 0 ;;
      [Pp]|[Pp][Ll][Uu][Gg][Ii][Nn]) echo "plugin"; return 0 ;;
      *) echo "  Please answer y, n, or plugin." >&2 ;;
    esac
  done
}

setup_skills() {
  local target_dir="$1"
  local skills_source="$2"
  shift 2
  local -a install_args=(
    --source "$skills_source"
    --target "$target_dir"
  )

  install_args+=("$@")

  print_status "Installing Specular skills into $target_dir..."
  # Isolated mode keeps the caller's CWD and PYTHONPATH from shadowing trusted setup code.
  if python3 -I "$PROJECT_ROOT/src/specular/skill_install.py" "${install_args[@]}"; then
    print_success "Skills configured in $target_dir"
  else
    SKILL_SETUP_INCOMPLETE=true
    print_warning "Specular skill installation is incomplete in $target_dir"
  fi
}

warn_local_skills_scope() {
  print_warning "Local skills are discoverable only when the agent starts in $PROJECT_ROOT or one of its subdirectories."
}

setup_claude_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"
  local scope="$5"

  print_status "Configuring $mcp_name MCP for Claude Code (scope: $scope)..."
  set +e
  CLAUDE_CONFIG_DIR="$CLAUDE_USER_CONFIG_DIR" "$CLAUDE_COMMAND" mcp add --transport stdio --scope "$scope" \
    "$mcp_name" \
    --env "SPECULAR_ROOT=$project_root" \
    -- \
    "$python_path" \
    "$server_path"
  local rc=$?
  set -e

  if [[ $rc -eq 0 ]]; then
    print_success "Claude MCP configured: $mcp_name (scope: $scope)"
  else
    print_warning "Claude MCP auto-config failed. Run manually:"
    echo "  CLAUDE_CONFIG_DIR=$CLAUDE_USER_CONFIG_DIR $CLAUDE_COMMAND mcp add --transport stdio --scope $scope --env SPECULAR_ROOT=$project_root $mcp_name -- $python_path $server_path"
  fi
}

setup_codex_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"

  print_status "Configuring $mcp_name MCP for Codex..."
  set +e
  codex mcp add "$mcp_name" \
    --env "SPECULAR_ROOT=$project_root" -- \
    "$python_path" \
    "$server_path"
  local rc=$?
  set -e

  if [[ $rc -eq 0 ]]; then
    print_success "Codex MCP configured: $mcp_name"
  else
    print_warning "Codex MCP auto-config failed. Run manually:"
    echo "  codex mcp add $mcp_name --env SPECULAR_ROOT=$project_root -- $python_path $server_path"
  fi
}

setup_agy_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"

  print_status "Configuring $mcp_name MCP for Antigravity CLI (agy)..."
  set +e
  agy mcp add \
    --env "SPECULAR_ROOT=$project_root" \
    "$mcp_name" \
    "$python_path" \
    "$server_path"
  local rc=$?
  set -e

  if [[ $rc -ne 0 ]]; then
    print_warning "agy MCP auto-config failed. Run manually:"
    echo "  agy mcp add --env SPECULAR_ROOT=$project_root $mcp_name $python_path $server_path"
    echo "  Then set \"timeoutSeconds\": $AGY_MCP_TIMEOUT_SECONDS in the \"$mcp_name\" entry in $AGY_MCP_CONFIG"
    return 0
  fi
  print_success "agy MCP configured: $mcp_name"

  # `agy mcp add` has no timeout option; set it in the entry the command wrote.
  local timeout_output
  local timeout_rc
  set +e
  timeout_output="$(python3 -I "$SCRIPT_DIR/setup_agy_mcp_timeout.py" \
    "$AGY_MCP_CONFIG" "$mcp_name" "$project_root" "$python_path" "$server_path" \
    "$AGY_MCP_TIMEOUT_SECONDS" 2>&1)"
  timeout_rc=$?
  set -e
  if [[ $timeout_rc -eq 0 ]]; then
    print_success "$timeout_output"
  else
    print_warning "$timeout_output"
  fi
}

setup_kiro_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"

  print_status "Configuring $mcp_name MCP for Kiro CLI..."
  set +e
  # No --force: an existing server of this name may belong to another checkout.
  kiro-cli mcp add \
    --name "$mcp_name" \
    --scope global \
    --command "$python_path" \
    --args "$server_path" \
    --env "SPECULAR_ROOT=$project_root"
  local rc=$?
  set -e

  if [[ $rc -eq 0 ]]; then
    print_success "Kiro CLI MCP configured: $mcp_name"
  else
    print_warning "Kiro CLI MCP auto-config failed (or $mcp_name already exists). To set it manually, run:"
    echo "  kiro-cli mcp add --name $mcp_name --scope global --force --command $python_path --args $server_path --env SPECULAR_ROOT=$project_root"
  fi
}

setup_codex_plugin() {
  local project_root="$1"
  local plugin_root="$2"

  print_status "Generating Specular Codex plugin..."
  python3 -I "$SCRIPT_DIR/setup_codex_plugin.py" \
    --project-root "$project_root" \
    --plugin-root "$plugin_root"
  print_success "Codex plugin configured: specular-codex@specular"
  print_status "Rerun specular setup and choose 'plugin' again to update the Codex plugin."
}

setup_python_tool_env() {
  local tool_name="$1"
  local tool_dir="$2"
  local venv_dir="$3"
  local python_path="$4"
  local requirements_file="${5:-}"

  if [[ ! -d "$tool_dir" ]]; then
    print_error "$tool_name directory not found: $tool_dir"
    exit 1
  fi

  print_status "Setting up $tool_name Python environment..."
  python3 -I -m venv "$venv_dir"
  "$python_path" -I -m pip install --upgrade pip

  if [[ -n "$requirements_file" && -f "$requirements_file" ]]; then
    "$python_path" -I -m pip install -r "$requirements_file"
  else
    "$python_path" -I -m pip install "mcp<2"
  fi

  print_success "$tool_name dependencies installed"
}

build_cfa_jar() {
  local project_root="$1"
  local cfa_dir="$2"

  if [[ ! -d "$cfa_dir" ]]; then
    print_error "CFA tool directory not found: $cfa_dir"
    exit 1
  fi

  if ! command_exists mvn; then
    print_error "mvn is required to build the CFA jar for spec_analyzer"
    exit 1
  fi

  print_status "Building CFA jar for spec_analyzer..."
  (
    cd "$cfa_dir"
    mvn package -DskipTests
  )
  print_success "CFA jar built"
}

# ─── Main ────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
source "$SCRIPT_DIR/copilot_mcp.sh"
# Run the remaining setup from the trusted checkout rather than the caller's directory.
cd "$PROJECT_ROOT"
TRACE_DEBUGGER_DIR="$PROJECT_ROOT/tools/trace_debugger"
TRACE_DEBUGGER_VENV="$TRACE_DEBUGGER_DIR/.venv"
TRACE_DEBUGGER_PYTHON="$TRACE_DEBUGGER_VENV/bin/python"
TRACE_DEBUGGER_SERVER="$TRACE_DEBUGGER_DIR/mcp_server.py"
TOOLS_CFA_DIR="$PROJECT_ROOT/tools/cfa"
SPEC_ANALYZER_DIR="$PROJECT_ROOT/tools/spec_analyzer"
SPEC_ANALYZER_VENV="$SPEC_ANALYZER_DIR/.venv"
SPEC_ANALYZER_PYTHON="$SPEC_ANALYZER_VENV/bin/python"
SPEC_ANALYZER_SERVER="$SPEC_ANALYZER_DIR/mcp_server.py"
INV_CHECKING_TOOL_DIR="$PROJECT_ROOT/tools/inv_checking_tool"
INV_CHECKING_TOOL_VENV="$INV_CHECKING_TOOL_DIR/.venv"
INV_CHECKING_TOOL_PYTHON="$INV_CHECKING_TOOL_VENV/bin/python"
INV_CHECKING_TOOL_SERVER="$INV_CHECKING_TOOL_DIR/mcp_server.py"
SKILLS_SOURCE="$PROJECT_ROOT/skills"
CODEX_PLUGIN_ROOT="$PROJECT_ROOT/.specular-codex"
# Match the launcher's --claude-alias contract exactly: NAME uses ~/.NAME.
CLAUDE_USER_CONFIG_DIR="$HOME/.${CLAUDE_ALIAS:-claude}"
CLAUDE_COMMAND="${SPECULAR_CLAUDE_COMMAND:-claude}"
COPILOT_USER_CONFIG_DIR="${COPILOT_HOME:-$HOME/.copilot}"
AGY_MCP_CONFIG="$HOME/.gemini/config/mcp_config.json"
# agy allows an MCP tool call 3 minutes (and a server 5 minutes to connect)
# unless the server's timeoutSeconds replaces both limits. The TLC-backed tools
# stop TLC at their own `timeout` argument: 300 s by default, and the trace
# validation guide suggests up to 1200 s for long traces; run_trace_debugging
# also waits up to 60 s for TLC to start. 30 minutes covers that with margin,
# so the tool's own timeout result reaches the agent first. A negative value
# would also drop the connect limit.
AGY_MCP_TIMEOUT_SECONDS=1800

print_status "Project root: $PROJECT_ROOT"

# ─── Prerequisites ───────────────────────────────────────────────────────────

if ! command_exists python3; then
  print_error "Python 3 is required but not found"
  exit 1
fi
if ! python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
  print_error "Python 3.10 or newer is required (python3 on PATH is $(python3 --version 2>&1) at $(command -v python3)). Install Python 3.10 or newer, put it first on PATH, and run specular setup again."
  exit 1
fi
print_success "Python found: $(python3 --version 2>&1)"

if ! command_exists java; then
  print_error "Java is required but not found"
  exit 1
fi
print_success "Java found: $(java -version 2>&1 | head -n1)"

if ! command_exists pip3; then
  print_error "pip3 is required but not found"
  exit 1
fi
print_success "pip3 found"

# ─── TLA+ JARs ──────────────────────────────────────────────────────────────

mkdir -p "$PROJECT_ROOT/lib"

print_status "Setting up TLA+ jars..."

if [[ ! -f "$PROJECT_ROOT/lib/tla2tools.jar" ]]; then
  TLA_TOOLS_URL="https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar"
  print_status "Downloading tla2tools.jar..."
  if command_exists wget; then
    wget -O "$PROJECT_ROOT/lib/tla2tools.jar" "$TLA_TOOLS_URL"
  elif command_exists curl; then
    curl -L -o "$PROJECT_ROOT/lib/tla2tools.jar" "$TLA_TOOLS_URL"
  else
    print_error "Need wget or curl to download tla2tools.jar"
    exit 1
  fi
  print_success "Downloaded tla2tools.jar"
else
  print_success "tla2tools.jar already exists"
fi

if [[ ! -f "$PROJECT_ROOT/lib/CommunityModules-deps.jar" ]]; then
  COMMUNITY_MODULES_URL="https://github.com/tlaplus/CommunityModules/releases/download/202505152026/CommunityModules-deps.jar"
  print_status "Downloading CommunityModules-deps.jar..."
  if command_exists wget; then
    wget -O "$PROJECT_ROOT/lib/CommunityModules-deps.jar" "$COMMUNITY_MODULES_URL"
  elif command_exists curl; then
    curl -L -o "$PROJECT_ROOT/lib/CommunityModules-deps.jar" "$COMMUNITY_MODULES_URL"
  else
    print_error "Need wget or curl to download CommunityModules-deps.jar"
    exit 1
  fi
  print_success "Downloaded CommunityModules-deps.jar"
else
  print_success "CommunityModules-deps.jar already exists"
fi

_tlc_out="$(java -cp "$PROJECT_ROOT/lib/tla2tools.jar" tlc2.TLC -help 2>&1 || true)"
if echo "$_tlc_out" | grep -q "TLA+"; then
  print_success "TLA+ tool invocation verified"
else
  print_warning "TLA+ verification command failed; check your Java/JAR setup"
fi

# ─── Python tool environments ────────────────────────────────────────────────

setup_python_tool_env \
  "trace debugger" \
  "$TRACE_DEBUGGER_DIR" \
  "$TRACE_DEBUGGER_VENV" \
  "$TRACE_DEBUGGER_PYTHON" \
  "$TRACE_DEBUGGER_DIR/requirements.txt"

build_cfa_jar "$PROJECT_ROOT" "$TOOLS_CFA_DIR"

setup_python_tool_env \
  "spec analyzer" \
  "$SPEC_ANALYZER_DIR" \
  "$SPEC_ANALYZER_VENV" \
  "$SPEC_ANALYZER_PYTHON" \
  "$SPEC_ANALYZER_DIR/requirements.txt"

setup_python_tool_env \
  "invariant checking tool" \
  "$INV_CHECKING_TOOL_DIR" \
  "$INV_CHECKING_TOOL_VENV" \
  "$INV_CHECKING_TOOL_PYTHON"

# Registered per CI invocation, not in the user's global Agent configuration.
setup_python_tool_env \
  "CI context control" \
  "$PROJECT_ROOT/tools/context_control" \
  "$PROJECT_ROOT/tools/context_control/.venv" \
  "$PROJECT_ROOT/tools/context_control/.venv/bin/python" \
  "$PROJECT_ROOT/tools/context_control/requirements.txt"

# ─── Skills directory check ──────────────────────────────────────────────────

# Registered per invocation for both ordinary and incremental runs.
setup_python_tool_env \
  "TLC task tools" \
  "$PROJECT_ROOT/tools/tlc_tools" \
  "$PROJECT_ROOT/tools/tlc_tools/.venv" \
  "$PROJECT_ROOT/tools/tlc_tools/.venv/bin/python" \
  "$PROJECT_ROOT/tools/tlc_tools/requirements.txt"

if [[ ! -d "$SKILLS_SOURCE" ]]; then
  print_error "Skills directory not found: $SKILLS_SOURCE"
  exit 1
fi

# ─── Agent setup (interactive) ───────────────────────────────────────────────

echo ""
print_status "Agent configuration"
echo ""

# MCP server list (name, python path, server path)
MCP_SERVERS=(
  "tracedebugger|$TRACE_DEBUGGER_PYTHON|$TRACE_DEBUGGER_SERVER"
  "spec_analyzer|$SPEC_ANALYZER_PYTHON|$SPEC_ANALYZER_SERVER"
  "inv_checking_tool|$INV_CHECKING_TOOL_PYTHON|$INV_CHECKING_TOOL_SERVER"
)

# --- Claude Code ---
echo -e "${BLUE}[1/3] Claude Code${NC}"
if ! command_exists "$CLAUDE_COMMAND"; then
  print_status "Claude Code CLI not found on PATH; skipping."
elif ask_yn "Install Specular for Claude Code?"; then
  scope="$(ask_scope "Claude Code")"
  if [[ "$scope" == "global" ]]; then
    setup_skills "$CLAUDE_USER_CONFIG_DIR/skills" "$SKILLS_SOURCE"
    for entry in "${MCP_SERVERS[@]}"; do
      IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
      setup_claude_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server" "user"
    done
  else
    setup_skills \
      "$PROJECT_ROOT/.claude/skills" \
      "$SKILLS_SOURCE" \
      --shadow-root "$CLAUDE_USER_CONFIG_DIR/skills"
    warn_local_skills_scope
    for entry in "${MCP_SERVERS[@]}"; do
      IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
      setup_claude_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server" "project"
    done
  fi
else
  print_status "Skipped Claude Code."
fi
echo ""

# --- Codex ---
echo -e "${BLUE}[2/3] Codex${NC}"
if command_exists codex; then
  codex_install="$(ask_codex_install)"
else
  codex_install="missing"
fi
case "$codex_install" in
  separate)
    scope="$(ask_scope "Codex")"
    if [[ "$scope" == "global" ]]; then
      setup_skills "$HOME/.agents/skills" "$SKILLS_SOURCE" --legacy-root "$HOME/.codex/skills"
    else
      setup_skills "$PROJECT_ROOT/.agents/skills" "$SKILLS_SOURCE"
      warn_local_skills_scope
    fi
    for entry in "${MCP_SERVERS[@]}"; do
      IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
      setup_codex_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server"
    done
    ;;
  plugin)
    print_warning "Codex does not currently support project-scoped plugin installation."
    if ask_yn "Continue with profile-wide Codex plugin installation?"; then
      setup_codex_plugin "$PROJECT_ROOT" "$CODEX_PLUGIN_ROOT"
    else
      print_status "Skipped Codex plugin installation."
      print_status "For project-local skills, rerun specular setup, choose 'y', then choose 'local'."
    fi
    ;;
  skip)
    print_status "Skipped Codex."
    ;;
  missing)
    print_status "Codex CLI not found on PATH; skipping."
    ;;
esac
echo ""

# --- Copilot CLI ---
echo -e "${BLUE}[3/3] GitHub Copilot CLI${NC}"
if ! command_exists copilot; then
  print_status "GitHub Copilot CLI not found on PATH; skipping."
elif ask_yn "Install Specular for GitHub Copilot CLI?"; then
  scope="$(ask_scope "Copilot CLI")"
  if [[ "$scope" == "global" ]]; then
    setup_skills \
      "$HOME/.agents/skills" \
      "$SKILLS_SOURCE" \
      --legacy-root "$HOME/.github/skills" \
      --shadow-root "$COPILOT_USER_CONFIG_DIR/skills"
  else
    setup_skills "$PROJECT_ROOT/.github/skills" "$SKILLS_SOURCE"
    warn_local_skills_scope
  fi
  setup_copilot_mcp_servers \
    "$COPILOT_USER_CONFIG_DIR" \
    "$PROJECT_ROOT" \
    "${MCP_SERVERS[@]}"
else
  print_status "Skipped Copilot CLI."
fi
echo ""

# ─── Done ────────────────────────────────────────────────────────────────────

for agent in opencode pi agy; do
  if command_exists "$agent" && ask_yn "Install Specular skills for $agent?"; then
    case "$agent" in
      opencode) setup_skills "${XDG_CONFIG_HOME:-$HOME/.config}/opencode/skills" "$SKILLS_SOURCE" ;;
      pi) setup_skills "${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/skills" "$SKILLS_SOURCE" ;;
      agy)
        scope="$(ask_scope "Antigravity CLI")"
        if [[ "$scope" == "global" ]]; then
          # Read by both the Antigravity app and agy. Newer agy versions also
          # read ~/.agents/skills, where Codex or Copilot setup may have put
          # another checkout's skills; a skill here takes precedence over those.
          setup_skills "$HOME/.gemini/config/skills" "$SKILLS_SOURCE"
        else
          # Workspace skills take precedence over global ones, so no global
          # copy needs removing (unlike Claude Code's --shadow-root).
          setup_skills "$PROJECT_ROOT/.agents/skills" "$SKILLS_SOURCE"
          warn_local_skills_scope
        fi
        for entry in "${MCP_SERVERS[@]}"; do
          IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
          setup_agy_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server"
        done
        ;;
    esac
  fi
done
# Pipeline prompts give Cursor the skill paths in this checkout. Installing the
# skills also serves interactive use, and ~/.cursor/skills takes precedence over
# same-named skills Cursor finds in ~/.claude/skills or ~/.agents/skills, which
# may belong to another checkout. Cursor has no `mcp add`; merge into its config.
if command_exists cursor-agent && ask_yn "Install Specular skills and MCP servers for Cursor CLI (~/.cursor)?"; then
  setup_skills "$HOME/.cursor/skills" "$SKILLS_SOURCE"
  for entry in "${MCP_SERVERS[@]}"; do
    IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
    set +e
    cursor_output="$(python3 -I "$SCRIPT_DIR/setup_cursor_mcp.py" \
      "$HOME/.cursor/mcp.json" "$mcp_name" "$PROJECT_ROOT" "$mcp_python" "$mcp_server" 2>&1)"
    cursor_rc=$?
    set -e
    if [[ $cursor_rc -eq 0 ]]; then
      print_success "$cursor_output"
    else
      print_warning "$cursor_output"
    fi
  done
fi
# Pipeline prompts give Kiro CLI the skill paths in this checkout. Installing the
# skills also serves interactive use. Kiro reads global skills from ~/.kiro/skills.
if command_exists kiro-cli && ask_yn "Install Specular skills and MCP servers for Kiro CLI (~/.kiro)?"; then
  setup_skills "$HOME/.kiro/skills" "$SKILLS_SOURCE"
  for entry in "${MCP_SERVERS[@]}"; do
    IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
    setup_kiro_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server"
  done
fi
print_status "CI context tools are registered automatically for incremental runs."
print_status "TLC task tools are registered automatically for Specular runs."
if command_exists copilot && ! "$PROJECT_ROOT/tools/context_control/.venv/bin/python" -c 'import copilot' >/dev/null 2>&1; then
  print_warning "Copilot context compaction needs Python 3.11+; other CI functionality remains available."
fi

if [[ "$SKILL_SETUP_INCOMPLETE" == true ]]; then
  print_warning "Setup completed with an incomplete Specular skill installation."
  setup_rc=1
else
  print_success "Setup completed."
  setup_rc=0
fi
print_status "Trace debugger Python: $TRACE_DEBUGGER_PYTHON"
print_status "Trace debugger server: $TRACE_DEBUGGER_SERVER"
print_status "Spec analyzer Python: $SPEC_ANALYZER_PYTHON"
print_status "Spec analyzer server: $SPEC_ANALYZER_SERVER"
print_status "Invariant checking tool Python: $INV_CHECKING_TOOL_PYTHON"
print_status "Invariant checking tool server: $INV_CHECKING_TOOL_SERVER"
exit "$setup_rc"
