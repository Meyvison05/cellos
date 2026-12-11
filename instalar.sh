#!/bin/bash
# Instala o Painel S22 no Ubuntu do UserLAnd
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "== 1/3 Instalando dependências =="
if ! command -v python3 >/dev/null || ! command -v curl >/dev/null || ! command -v tar >/dev/null; then
  sudo apt-get update
  sudo apt-get install -y python3 curl tar ca-certificates
else
  echo "python3, curl e tar já estão instalados."
fi
chmod +x "$DIR"/*.sh

echo "== 2/3 Crie a senha do painel =="
python3 "$DIR/painel.py" senha

echo "== 3/3 Ligando o início automático =="
if ! grep -qF "$DIR/iniciar.sh" "$HOME/.bashrc" 2>/dev/null; then
  echo "bash \"$DIR/iniciar.sh\" >/dev/null 2>&1  # painel-s22" >> "$HOME/.bashrc"
  echo "O painel vai ligar sozinho sempre que a sessão do UserLAnd abrir."
fi

bash "$DIR/iniciar.sh"
