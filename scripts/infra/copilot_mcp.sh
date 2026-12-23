#!/usr/bin/env bash

# Copilot CLI MCP setup helpers. This file is sourced by setup.sh.

copilot_mcp_cli_available() {
  local config_dir="$1"
  local version_text
  local version_major
  local version_minor
  local version_patch

  if ! command -v copilot >/dev/null 2>&1; then
    return 1
  fi

  if ! version_text="$(COPILOT_HOME="$config_dir" copilot --version </dev/null 2>&1)"; then
    return 1
  fi
  if [[ ! "$version_text" =~ ([0-9]+)\.([0-9]+)\.([0-9]+) ]]; then
    return 1
  fi
  version_major="${BASH_REMATCH[1]}"
  version_minor="${BASH_REMATCH[2]}"
  version_patch="${BASH_REMATCH[3]}"

  ((
    version_major > 1 ||
      (version_major == 1 && version_minor > 0) ||
      (version_major == 1 && version_minor == 0 && version_patch >= 21)
  ))
}

copilot_user_mcp_config_status() {
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  python3 -I -B "$script_dir/runtime_setup.py" copilot-status "$@"
}

print_copilot_mcp_add_command() {
  local config_dir="$1"
  local project_root="$2"
  local mcp_name="$3"
  local python_path="$4"
  local server_path="$5"

  printf '  COPILOT_HOME=%q copilot mcp add %q --env %q -- %q %q\n' \
    "$config_dir" \
    "$mcp_name" \
    "SPECULAR_ROOT=$project_root" \
    "$python_path" \
    "$server_path"
}

setup_copilot_mcp_server() {
  local config_dir="$1"
  local project_root="$2"
  local mcp_name="$3"
  local python_path="$4"
  local server_path="$5"
  local config_status
  local config_source
  local add_output
  local add_rc=0

  print_status "Configuring $mcp_name MCP for GitHub Copilot CLI..."

  config_status="$(copilot_user_mcp_config_status \
    "$config_dir" \
    "$mcp_name" \
    "$project_root" \
    "$python_path" \
    "$server_path")"
  case "$config_status" in
    match:*)
      config_source="${config_status#match:}"
      print_success "Copilot MCP already configured: $mcp_name (source: $config_source)"
      return 0
      ;;
    stale)
      # Only a user-scope, unrestricted Specular entry can be migrated.
      if needs_registration copilot "$mcp_name"; then
        print_warning "Copilot MCP '$mcp_name' changed during setup. Run setup again."
      fi
      return 0
      ;;
    conflict:*)
      config_source="${config_status#conflict:}"
      print_warning "Copilot MCP '$mcp_name' from $config_source configuration conflicts with Specular and was left unchanged."
      print_status "Review the active Copilot MCP configuration before rerunning setup."
      return 0
      ;;
    invalid)
      print_warning "Copilot MCP configuration could not be validated by Copilot and was left unchanged."
      return 0
      ;;
    symlink)
      print_warning "Copilot MCP configuration at $config_dir/mcp-config.json is a symbolic link and was left unchanged."
      print_status "Configure the Specular MCP servers manually to preserve the symbolic link."
      return 0
      ;;
    absent)
      ;;
    *)
      print_warning "Copilot user MCP configuration at $config_dir/mcp-config.json was not recognized and was left unchanged."
      return 0
      ;;
  esac

  add_output="$(COPILOT_HOME="$config_dir" copilot mcp add "$mcp_name" \
    --env "SPECULAR_ROOT=$project_root" -- \
    "$python_path" \
    "$server_path" </dev/null 2>&1)" || add_rc=$?

  if [[ $add_rc -eq 0 ]]; then
    print_success "Copilot MCP configured: $mcp_name"
    return 0
  fi

  print_warning "Copilot MCP auto-config failed for '$mcp_name'; existing configuration was not changed."
  if [[ -n "$add_output" ]]; then
    printf '  %s\n' "$add_output"
  fi
  print_status "Run manually after resolving the error:"
  print_copilot_mcp_add_command \
    "$config_dir" \
    "$project_root" \
    "$mcp_name" \
    "$python_path" \
    "$server_path"
}

setup_copilot_mcp_servers() {
  local config_dir="$1"
  local project_root="$2"
  shift 2
  local entry
  local mcp_name
  local mcp_python
  local mcp_server

  if [[ "$config_dir" != /* ]]; then
    config_dir="$project_root/$config_dir"
  fi

  if ! copilot_mcp_cli_available "$config_dir"; then
    print_warning "Automatic Copilot MCP setup requires Copilot CLI 1.0.21 or newer; upgrade to the latest Copilot CLI."
    return 0
  fi

  for entry in "$@"; do
    IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
    setup_copilot_mcp_server \
      "$config_dir" \
      "$project_root" \
      "$mcp_name" \
      "$mcp_python" \
      "$mcp_server"
  done
}
