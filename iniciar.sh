#!/bin/bash
# Liga o Painel S22 em segundo plano
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME/.painel"
PIDF="$HOME/.painel/painel.pid"

# Confere se o processo é mesmo o painel: depois de reiniciar o celular, o número pode ser de outro programa
if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null \
   && tr '\0' ' ' < "/proc/$(cat "$PIDF")/cmdline" 2>/dev/null | grep -q 'painel\.py'; then
  echo "O painel já está rodando."
  exit 0
fi

if command -v setsid >/dev/null; then
  setsid nohup python3 "$DIR/painel.py" >> "$HOME/.painel/painel.log" 2>&1 < /dev/null &
else
  nohup python3 "$DIR/painel.py" >> "$HOME/.painel/painel.log" 2>&1 < /dev/null &
fi
echo $! > "$PIDF"
sleep 1

if kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  IP=$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -m1 -E '^192\.168\.|^10\.|^172\.')
  echo "Painel ligado: abra http://${IP:-IP-DO-CELULAR}:8080 no navegador"
else
  echo "O painel não ligou. Últimas linhas do log:"
  tail -n 15 "$HOME/.painel/painel.log"
fi
