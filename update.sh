#!/usr/bin/env bash
# KHP Panel — one-command updater, run as ROOT via sudo from the panel.
# Installed once by the admin (see SPEC-v6271.md): the panel service
# (www-data) may run ONLY this file as root, so Settings -> Update
# works with one tap and no Termius command afterwards.
# What it does: git pull --ff-only + pip install + systemctl restart.
# It never touches the DB or secret.key (untracked). Every run logs
# to /opt/khp-panel/backups/panel-update.log.
set -euo pipefail
LOG=/opt/khp-panel/backups/panel-update.log
if [ "${1:-}" = "--check" ]; then
  # Pre-flight probe used by the panel before starting an update:
  # proves sudo works for this exact command. Does nothing.
  echo "khp-panel-update: ok"
  exit 0
fi
{
  echo "--- update started $(date -Is) ---"
  git -c safe.directory=/opt/khp-panel -C /opt/khp-panel pull --ff-only
  /opt/khp-panel/.venv/bin/pip install -q -r /opt/khp-panel/requirements.txt
  echo "--- restarting khp-panel ---"
  systemctl restart khp-panel
  echo "--- update done $(date -Is) ---"
} >> "$LOG" 2>&1
