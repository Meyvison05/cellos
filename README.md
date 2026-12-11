# 🪐 Painel S22

Transforma um celular Android em um servidor caseiro, com um painel web no estilo desktop:
apps auto-hospedados, arquivos, monitor, terminal e loja, tudo pelo navegador.

Feito para rodar no **Ubuntu do [UserLAnd](https://userland.tech/)**: sem root, sem Docker e sem systemd.
O painel é um único arquivo Python que só usa a biblioteca padrão.

## O que tem

- **Tela inicial tipo desktop**: saudação, clima, widgets de pastas, armazenamento e uso ao vivo
  (CPU, memória e temperatura), grade de apps em páginas e dock flutuante.
- **Busca rápida** (Ctrl K): apps, pastas, ajustes e ações.
- **Loja de apps** que rodam nativos em ARM64, sem Docker:
  Nextcloud + Memories, Jellyfin, Navidrome, AdGuard Home, VS Code (code-server), File Browser,
  MariaDB, phpMyAdmin, Syncthing, Gitea, Memos, qBittorrent, Kavita, Glance, Gotify, ntfy, Shiori e Vikunja.
- **Sites PHP**: crie um site a partir de uma pasta (Laravel é detectado sozinho).
- **Importador de imagens Docker** (`importador.py`): baixa uma imagem do Docker Hub ou do GHCR
  para ARM64 e extrai em uma pasta, sem precisar do Docker.
- **Monitor**: memória e CPU de cada app, com botões para parar e iniciar.
- **Senhas**: escolha a senha no primeiro acesso, troque quando quiser e redefina senhas
  esquecidas (Nextcloud, Jellyfin e Navidrome), confirmando com a senha do painel.
- **Arquivos**: navegar, enviar, renomear, apagar, galeria de fotos e player de vídeo e música.
- **Terminal** do Ubuntu no navegador.
- Início automático dos apps, papéis de parede e tema claro ou escuro.

## Instalação

No Ubuntu do UserLAnd:

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/SEU-USUARIO/painel-s22.git
cd painel-s22
bash instalar.sh
```

O instalador pede a senha do painel e liga o início automático.
Depois é só abrir `http://IP-DO-CELULAR:8080` no navegador.

Alguns apps precisam de pacotes extras. Instale só os que for usar:

```bash
sudo apt-get install -y php-cli php-fpm php-mysql php-gd php-curl php-xml php-mbstring php-zip php-intl mariadb-server nginx
```

## Comandos

| Comando | O que faz |
| --- | --- |
| `bash iniciar.sh` | Liga o painel em segundo plano |
| `bash parar.sh` | Desliga o painel (os apps continuam rodando) |
| `python3 painel.py senha` | Troca a senha do painel |

## Limitações do Android sem root

- Só portas acima de 1024. O DNS do AdGuard fica na porta 5353, não na 53.
- O `/proc/stat` do UserLAnd não muda, então o uso de CPU é estimado pela frequência dos núcleos.
- O Android pode encerrar processos em segundo plano. Deixe o UserLAnd fora da otimização de bateria.

## Segurança

- **Não exponha o painel direto na internet.** Para acesso de fora de casa, use uma VPN como o
  [Tailscale](https://tailscale.com/).
- As configurações, senhas e dados dos apps ficam em `~/.painel/`, fora deste repositório.
  Faça backup dessa pasta separadamente e nunca a envie para o GitHub.

## Estrutura

| Arquivo | Descrição |
| --- | --- |
| `painel.py` | Servidor web, API, receitas dos apps e interface (HTML, CSS e JS embutidos) |
| `importador.py` | Baixa imagens Docker sem o Docker |
| `instalar.sh`, `iniciar.sh`, `parar.sh` | Instalação e controle do painel |
