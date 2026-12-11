#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SKILL_DIR="${HOME}/.copilot/skills/feature-workspace"
SHELL_RC="${HOME}/.bashrc"

mkdir -p "${BIN_DIR}" "${SKILL_DIR}"

chmod +x "${REPO_DIR}/ws.py"
ln -sf "${REPO_DIR}/ws.py" "${BIN_DIR}/ws-cli"
cp "${REPO_DIR}/skills/feature-workspace/SKILL.md" "${SKILL_DIR}/SKILL.md"

if [ -f "${SHELL_RC}" ] && ! grep -q 'ws-cli init-shell' "${SHELL_RC}"; then
  printf '\n# ws — workspace TUI & switcher\neval "$(ws-cli init-shell)"\n' >> "${SHELL_RC}"
  echo "Added ws() shell wrapper to ${SHELL_RC}"
fi

echo "Installed:"
echo "  CLI:   ${BIN_DIR}/ws-cli -> ${REPO_DIR}/ws.py"
echo "  Skill: ${SKILL_DIR}/SKILL.md"
echo ""
echo "Run 'source ~/.bashrc && ws' to start."
