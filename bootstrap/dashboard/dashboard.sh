#!/bin/bash
# Monitor dashboard: one full-screen nodedash TUI in tmux session "dash".
# View it over ssh with: tmux attach -t dash   (old layout: dashboard.sh.bak)
CMD="while true; do python3 $HOME/bin/nodedash.py; sleep 2; done"
if ! tmux has-session -t dash 2>/dev/null; then
  tmux new-session -d -s dash -x "$(tput cols)" -y "$(tput lines)" "$CMD"
  tmux set -t dash status off
  tmux set -t dash mouse on
fi
exec tmux attach -t dash
