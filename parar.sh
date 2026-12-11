#!/bin/bash
# Desliga o Painel S22 (os apps que ele iniciou continuam rodando)
PIDF="$HOME/.painel/painel.pid"
if [ -f "$PIDF" ] && kill "$(cat "$PIDF")" 2>/dev/null; then
  echo "Painel desligado."
else
  echo "O painel não estava rodando."
fi
rm -f "$PIDF"
