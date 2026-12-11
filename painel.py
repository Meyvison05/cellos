#!/usr/bin/env python3
"""CellOS - um painel estilo CasaOS para o Ubuntu do UserLAnd (sem Docker).

Uso:
  python3 painel.py senha   -> define a senha do painel
  python3 painel.py         -> inicia o painel (porta 8080)
"""
import base64
import getpass
import hashlib
import json
import mimetypes
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".painel")
APPS_DIR = os.path.join(BASE, "apps")
CONFIG_FILE = os.path.join(BASE, "config.json")
WALLPAPER = os.path.join(BASE, "wallpaper")
SESSION_DAYS = 7
VERSION = "3.6.1"

# ---------------------------------------------------------------- configuração

def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    os.makedirs(BASE, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, CONFIG_FILE)


CFG_LOCK = threading.Lock()


def update_config(fn):
    with CFG_LOCK:
        cfg = load_config()
        fn(cfg)
        save_config(cfg)


def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


def check_pw(pw):
    cfg = load_config()
    if "hash" not in cfg:
        return False
    return secrets.compare_digest(hash_pw(pw, cfg["salt"]), cfg["hash"])


def set_password_cli():
    while True:
        a = getpass.getpass("Nova senha do painel: ")
        if len(a) < 4:
            print("Use pelo menos 4 caracteres.")
            continue
        b = getpass.getpass("Repita a senha: ")
        if a != b:
            print("As senhas não batem, tente de novo.")
            continue
        break
    salt = secrets.token_hex(16)

    def apply(cfg):
        cfg["salt"] = salt
        cfg["hash"] = hash_pw(a, salt)
    update_config(apply)
    print("Senha salva.")

# ---------------------------------------------------------------- sistema

def read_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:
        return None


def storage_roots():
    roots = {"home": HOME}
    for p in ("/storage/internal", "/sdcard", "/storage/emulated/0"):
        if os.path.isdir(p) and os.access(p, os.R_OK):
            roots["celular"] = p
            break
    # No UserLAnd, /storage/internal é a pasta do próprio app; as pastas reais
    # do aparelho (Download, DCIM, Music...) ficam em /sdcard.
    if (os.path.isdir("/sdcard") and os.access("/sdcard", os.R_OK)
            and os.path.realpath(roots.get("celular", "")) != os.path.realpath("/sdcard")):
        roots["aparelho"] = "/sdcard"
    return roots


CPU = {"pct": None}


def _read_cpu():
    with open("/proc/stat") as f:
        vals = [int(x) for x in f.readline().split()[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return idle, sum(vals)


HW = {"hist": [], "temp_cpu": None, "temp_gpu": None, "ghz": None, "ips": {}, "ips_t": 0}


def _read_sensors():
    import glob
    cpu, gpu = [], []
    for z in glob.glob("/sys/class/thermal/thermal_zone*"):
        t, v = read_file(z + "/type"), read_file(z + "/temp")
        if not t or not v or not v.lstrip("-").isdigit():
            continue
        c = int(v) / 1000
        if not 0 < c < 130:
            continue
        if t.startswith("cpu"):
            cpu.append(c)
        elif t.startswith("gpu"):
            gpu.append(c)
    HW["temp_cpu"] = round(max(cpu), 1) if cpu else None
    HW["temp_gpu"] = round(max(gpu), 1) if gpu else None
    freqs = [int(f) for f in (read_file(p) for p in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq"))
             if f and f.isdigit()]
    HW["ghz"] = round(max(freqs) / 1e6, 2) if freqs else None


def get_ips():
    """IP do Wi-Fi e do Tailscale (100.64.0.0/10), atualizados a cada 30 s."""
    if time.time() - HW["ips_t"] < 30:
        return HW["ips"]
    ips = {}
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, timeout=3).stdout.decode("utf-8", "replace").split()
    except Exception:
        out = []
    for ip in out:
        parts = ip.split(".")
        if len(parts) != 4:
            continue
        if parts[0] == "100" and 64 <= int(parts[1]) <= 127:
            ips.setdefault("tailscale", ip)
        elif ip.startswith(("192.168.", "10.", "172.")):
            ips.setdefault("lan", ip)
    HW.update(ips=ips, ips_t=time.time())
    return ips


def _freq_load():
    """Uso estimado pela frequência dos núcleos (o proot do UserLAnd mostra um /proc/stat parado)."""
    import glob
    loads = []
    for d in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq"):
        lo, hi, cur = (read_file(f"{d}/{n}") for n in ("cpuinfo_min_freq", "cpuinfo_max_freq", "scaling_cur_freq"))
        if lo and hi and cur and lo.isdigit() and hi.isdigit() and cur.isdigit() and int(hi) > int(lo):
            loads.append(max(0.0, min(1.0, (int(cur) - int(lo)) / (int(hi) - int(lo)))))
    return round(100 * sum(loads) / len(loads), 1) if loads else None


def cpu_loop():
    prev, parado = None, 0
    while True:
        pct = None
        try:
            cur = _read_cpu()
            if prev and cur[1] > prev[1]:
                pct, parado = round(100 * (1 - (cur[0] - prev[0]) / (cur[1] - prev[1])), 1), 0
            elif prev:
                parado += 1
            prev = cur
        except Exception:
            parado = 99
        if pct is None and parado >= 2:
            pct = _freq_load()
            CPU["est"] = pct is not None
        else:
            CPU["est"] = False
        CPU["pct"] = pct if pct is not None else (CPU["pct"] if parado < 2 else None)
        if pct is not None:
            HW["hist"] = (HW["hist"] + [pct])[-30:]
        try:
            _read_sensors()
        except Exception:
            pass
        time.sleep(2)


def system_status():
    s = {"cpu": CPU["pct"], "cpu_est": CPU.get("est", False), "cores": os.cpu_count(), "arch": platform.machine(),
         "host": platform.node(), "versao": VERSION, "kernel": platform.release(),
         "hist": HW["hist"], "temp_cpu": HW["temp_cpu"], "temp_gpu": HW["temp_gpu"], "ghz": HW["ghz"],
         "ips": get_ips()}
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0]) * 1024
        avail = mem.get("MemAvailable", mem.get("MemFree", 0))
        s["mem"] = {"total": mem["MemTotal"], "used": mem["MemTotal"] - avail,
                    "cache": mem.get("Cached", 0) + mem.get("Buffers", 0),
                    "swap_total": mem.get("SwapTotal", 0),
                    "swap_used": mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)}
    except Exception:
        s["mem"] = None
    la = read_file("/proc/loadavg")
    s["load"] = la.split()[:3] if la else None
    up = read_file("/proc/uptime")
    s["uptime"] = float(up.split()[0]) if up else None
    disks, seen = [], set()
    for name, p in storage_roots().items():
        try:
            st = os.statvfs(p)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            key = (total, getattr(st, "f_fsid", None))
            if key in seen:  # a pasta do celular costuma estar no mesmo disco do Ubuntu
                continue
            seen.add(key)
            disks.append({"name": name, "path": p, "total": total, "used": total - free})
        except Exception:
            pass
    s["disks"] = disks
    bat = None
    d = "/sys/class/power_supply/battery"
    cap = read_file(d + "/capacity")
    if cap and cap.isdigit():
        t = read_file(d + "/temp")
        bat = {"pct": int(cap), "status": read_file(d + "/status"),
               "temp": int(t) / 10 if t and t.lstrip("-").isdigit() else None}
    s["battery"] = bat
    osr = {}
    for line in (read_file("/etc/os-release") or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            osr[k] = v.strip('"')
    s["os"] = osr.get("PRETTY_NAME", platform.system())
    return s

# ---------------------------------------------------------------- arquivos

def resolve(rel):
    rel = (rel or "").strip("/")
    roots = storage_roots()
    name, _, rest = rel.partition("/")
    if name not in roots:
        raise PermissionError("Local inválido")
    base = os.path.realpath(roots[name])
    full = os.path.realpath(os.path.join(base, rest))
    if full != base and not full.startswith(base + os.sep):
        raise PermissionError("Fora da área permitida")
    return full


def list_dir(rel):
    rel = (rel or "").strip("/")
    if not rel:
        return [{"name": n, "dir": True, "size": None, "mtime": None} for n in storage_roots()]
    # No UserLAnd, o Android libera cada pasta do aparelho separadamente: sem a liberação,
    # a leitura falha ou fica parada esperando. Por isso lê em outra thread, com limite de tempo.
    out = {}

    def ler():
        try:
            out["itens"] = _ler_pasta(resolve(rel))
        except Exception as e:
            out["erro"] = e

    t = threading.Thread(target=ler, daemon=True)
    t.start()
    t.join(15)
    if t.is_alive():
        raise ValueError("O Android não respondeu ao abrir esta pasta. Veja se há um pedido de "
                         "permissão do UserLAnd na tela do celular.")
    e = out.get("erro")
    if isinstance(e, PermissionError) and e.errno:
        raise ValueError("O Android não deixou o UserLAnd abrir esta pasta. Libere o acesso a ela no celular.")
    if e:
        raise e
    return out["itens"]


def _ler_pasta(full):
    items = []
    with os.scandir(full) as it:
        for e in it:
            try:
                st = e.stat()
                isdir = e.is_dir()
                items.append({"name": e.name, "dir": isdir,
                              "size": None if isdir else st.st_size, "mtime": st.st_mtime})
            except OSError:
                items.append({"name": e.name, "dir": False, "size": None, "mtime": None})
    items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return items


def safe_name(name):
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
        raise ValueError("Nome inválido")
    return name

# ---------------------------------------------------------------- apps

# Função auxiliar usada pelos instaladores: acha o link de download na última versão do GitHub.
GH = r'''gh_asset(){ curl -fsSL "https://api.github.com/repos/$1/releases/latest" | grep -o "https://[^\"]*$2" | head -n1; }
unz(){ python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$1" "$2"; }
'''

GLANCE_YML = r'''cat > "$DIR/glance.yml" <<'EOF'
server:
  port: 8073
pages:
  - name: Início
    columns:
      - size: small
        widgets:
          - type: calendar
      - size: full
        widgets:
          - type: reddit
            subreddit: selfhosted
          - type: hacker-news
EOF'''

# Apps portados do Docker: o importador baixa a imagem ARM64 do registro para $DIR/rootfs
# e os programas rodam com o carregador (ld-linux) da própria imagem, sem Docker nem root.
DOCKER = r'''docker_baixar(){ python3 "$PAINEL_DIR/importador.py" baixar "$1" "$DIR"; }
'''
RODAR = r'''R="$DIR/rootfs"
LP="$R/lib/aarch64-linux-gnu:$R/usr/lib/aarch64-linux-gnu:$R/usr/local/lib:$R/lib:$R/usr/lib"
rodar(){ exec "$R/lib/ld-linux-aarch64.so.1" --library-path "$LP" "$@"; }
'''
# certificado próprio para HTTPS (o cofre do Vaultwarden só abre em HTTPS)
CERT = r'''SAN="DNS:localhost,DNS:$(hostname)"
for ip in $(hostname -I 2>/dev/null); do case "$ip" in *:*) ;; *) SAN="$SAN,IP:$ip";; esac; done
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=CellOS" -addext "subjectAltName=$SAN" \
  -keyout "$DIR/key.pem" -out "$DIR/cert.pem" 2>/dev/null
'''

# Nextcloud: nginx + PHP-FPM rodando como usuário comum, tudo dentro de $DIR.
NC_NGINX = r'''worker_processes 2;
pid __DIR__/run/nginx.pid;
error_log __DIR__/log/nginx-error.log;
events { worker_connections 512; }
http {
  include /etc/nginx/mime.types;
  types { text/javascript mjs; }
  default_type application/octet-stream;
  access_log off;
  absolute_redirect off;
  client_body_temp_path __DIR__/run/body; fastcgi_temp_path __DIR__/run/fcgi; proxy_temp_path __DIR__/run/proxy;
  uwsgi_temp_path __DIR__/run/uwsgi; scgi_temp_path __DIR__/run/scgi;
  upstream php { server unix:__DIR__/run/fpm.sock; }
  server {
    listen 8076;
    root __DIR__/nextcloud;
    index index.php index.html /index.php$request_uri;
    client_max_body_size 16G;
    client_body_buffer_size 512k;
    fastcgi_buffers 64 4K;
    location = /robots.txt { allow all; }
    location ^~ /.well-known {
      location = /.well-known/carddav { return 301 /remote.php/dav/; }
      location = /.well-known/caldav { return 301 /remote.php/dav/; }
      return 301 /index.php$request_uri;
    }
    location ~ ^/(?:build|tests|config|lib|3rdparty|templates|data)(?:$|/) { return 404; }
    location ~ ^/(?:\.|autotest|occ|issue|indie|db_|console) { return 404; }
    location ~ \.php(?:$|/) {
      rewrite ^/(?!index|remote|public|cron|core\/ajax\/update|status|ocs\/v[12]|updater\/.+|ocs-provider\/.+) /index.php$request_uri;
      fastcgi_split_path_info ^(.+?\.php)(/.*)$;
      set $path_info $fastcgi_path_info;
      try_files $fastcgi_script_name =404;
      include /etc/nginx/fastcgi_params;
      fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;
      fastcgi_param PATH_INFO $path_info;
      fastcgi_param modHeadersAvailable true;
      fastcgi_param front_controller_active true;
      fastcgi_pass php;
      fastcgi_intercept_errors on;
      fastcgi_request_buffering off;
      fastcgi_max_temp_file_size 0;
      fastcgi_read_timeout 3600;
    }
    location ~ \.(?:css|js|mjs|svg|gif|ico|jpg|png|webp|wasm|tflite|map|ogg|flac)$ { try_files $uri /index.php$request_uri; expires 6M; }
    location ~ \.(otf|woff2?)$ { try_files $uri /index.php$request_uri; expires 7d; }
    location /remote { return 301 /remote.php$request_uri; }
    location / { try_files $uri $uri/ /index.php$request_uri; }
  }
}
'''

NC_FPM = r'''[global]
pid = __DIR__/run/fpm.pid
error_log = __DIR__/log/fpm.log
daemonize = no
[nextcloud]
listen = __DIR__/run/fpm.sock
pm = dynamic
pm.max_children = 6
pm.start_servers = 2
pm.min_spare_servers = 1
pm.max_spare_servers = 3
clear_env = no
php_admin_value[memory_limit] = 512M
php_admin_value[upload_max_filesize] = 16G
php_admin_value[post_max_size] = 16G
php_admin_value[max_execution_time] = 3600
php_admin_value[max_input_time] = 3600
php_admin_value[output_buffering] = 0
'''

NC_EXTRA = r'''<?php
$CONFIG = array (
  'trusted_domains' => array ('localhost', '127.0.0.1', '192.168.*', '10.*', '172.*', '100.*', 'galaxy-s22*', '*.ts.net'),
  'default_phone_region' => 'BR',
  'default_language' => 'pt_BR',
  'default_locale' => 'pt_BR',
  'maintenance_window_start' => 4,
  'preview_max_x' => 2048,
  'preview_max_y' => 2048,
);
'''

SENHA = r'''[ -s "$DIR/senha.txt" ] || head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16 > "$DIR/senha.txt"
'''

APPS = {
    "mariadb": {
        "logo": "svg/mariadb.svg", "sem_web": True, "senha_livre": {"min": 8},
        "name": "MariaDB (MySQL)", "icon": "🐬", "port": 3306, "cat": "PHP e bancos",
        "desc": "Banco de dados MySQL para os seus sites PHP.",
        "install": r'''command -v /usr/sbin/mariadbd >/dev/null || { echo "Instale antes: sudo apt-get install -y mariadb-server"; exit 1; }
mkdir -p "$DIR/data" "$DIR/run"
mariadb-install-db --no-defaults --datadir="$DIR/data" --auth-root-authentication-method=normal --skip-test-db''',
        "start": SENHA + r'''P="$(cat "$DIR/senha.txt")"
mkdir -p "$DIR/run"
cat > "$DIR/init.sql" <<EOF
ALTER USER 'root'@'localhost' IDENTIFIED BY '$P';
CREATE USER IF NOT EXISTS 'painel'@'%' IDENTIFIED BY '$P';
ALTER USER 'painel'@'%' IDENTIFIED BY '$P';
GRANT ALL PRIVILEGES ON *.* TO 'painel'@'%' WITH GRANT OPTION;
EOF
exec /usr/sbin/mariadbd --no-defaults --datadir="$DIR/data" --socket="$DIR/run/mysqld.sock" \
  --pid-file="$DIR/run/mysqld.pid" --port=3306 --bind-address=127.0.0.1 --skip-name-resolve --init-file="$DIR/init.sql"''',
        "note": "Nos seus apps use: servidor 127.0.0.1, porta 3306, usuário painel e a senha abaixo. "
                "(Use 127.0.0.1, não localhost.)",
    },
    "nextcloud": {
        "logo": "svg/nextcloud.svg", "precisa": ["mariadb"],
        "name": "Nextcloud + Memories", "icon": "☁️", "port": 8076, "cat": "Arquivos",
        "desc": "Seu Google Drive e Google Fotos: arquivos, fotos com linha do tempo e mapa, contatos e "
                "agenda, com backup automático pelo app do celular.",
        "install": GH + r'''for b in /usr/sbin/nginx /usr/sbin/php-fpm8.5; do [ -x $b ] || { echo "Falta $b: sudo apt-get install -y nginx php-fpm"; exit 1; }; done
MP="$(cat "$HOME/.painel/apps/mariadb/senha.txt" 2>/dev/null)"
for t in $(seq 30); do mariadb -h127.0.0.1 -upainel -p"$MP" -e 'select 1' >/dev/null 2>&1 && break; sleep 2; done
mariadb -h127.0.0.1 -upainel -p"$MP" -e 'select 1' >/dev/null 2>&1 || { echo "Inicie o MariaDB na aba Apps antes de instalar o Nextcloud."; exit 1; }
echo "Criando o banco de dados nextcloud no MariaDB"
NP=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
mariadb -h127.0.0.1 -upainel -p"$MP" <<EOF
DROP DATABASE IF EXISTS nextcloud;
CREATE DATABASE nextcloud CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE USER IF NOT EXISTS 'nextcloud'@'%' IDENTIFIED BY '$NP';
ALTER USER 'nextcloud'@'%' IDENTIFIED BY '$NP';
GRANT ALL PRIVILEGES ON nextcloud.* TO 'nextcloud'@'%';
EOF
echo "Baixando o Nextcloud"
curl -fL -o "$DIR/nc.zip" "https://download.nextcloud.com/server/releases/latest.zip"
echo "Descompactando (leva alguns minutos)"
rm -rf "$DIR/nextcloud" && unz "$DIR/nc.zip" "$DIR" && rm "$DIR/nc.zip"
mkdir -p "$DIR/data" "$DIR/run" "$DIR/log" "$DIR/nginx"
chmod 770 "$DIR/data"
cat > "$DIR/nginx.conf" <<'EOF'
''' + NC_NGINX + r'''EOF
cat > "$DIR/fpm.conf" <<'EOF'
''' + NC_FPM + r'''EOF
cat > "$DIR/nextcloud/config/painel.config.php" <<'EOF'
''' + NC_EXTRA + r'''EOF
cat > "$DIR/nextcloud/config/autoconfig.php" <<EOF
<?php
\$AUTOCONFIG = array('dbtype' => 'mysql', 'dbname' => 'nextcloud', 'dbuser' => 'nextcloud', 'dbpass' => '$NP',
  'dbhost' => '127.0.0.1:3306', 'dbtableprefix' => 'oc_', 'directory' => '$DIR/data');
EOF
sed -i "s#__DIR__#$DIR#g" "$DIR/nginx.conf" "$DIR/fpm.conf"
/usr/sbin/nginx -t -p "$DIR/nginx" -e "$DIR/log/nginx-error.log" -c "$DIR/nginx.conf"''',
        "start": r'''mkdir -p "$DIR/run" "$DIR/log"
OCC="php $DIR/nextcloud/occ"
/usr/sbin/php-fpm8.5 -F -y "$DIR/fpm.conf" &
# tarefas de fundo do Nextcloud a cada 5 minutos
( while sleep 300; do php -f "$DIR/nextcloud/cron.php" >/dev/null 2>&1; done ) &
# depois que você criar o administrador, instala o Memories (fotos) sozinho
( [ -f "$DIR/.memories" ] && exit 0
  until $OCC status 2>/dev/null | grep -q 'installed: true'; do sleep 20; done
  echo "Nextcloud configurado: instalando o Memories"
  $OCC background:cron
  $OCC app:install memories || $OCC app:enable memories
  $OCC app:enable memories && touch "$DIR/.memories" ) &
exec /usr/sbin/nginx -p "$DIR/nginx" -e "$DIR/log/nginx-error.log" -c "$DIR/nginx.conf" -g 'daemon off;' ''',
        "note": "Precisa do MariaDB rodando. No primeiro acesso você escolhe o usuário e a senha do administrador. "
                "O Memories (fotos) é instalado sozinho logo depois. App para celular: Nextcloud.",
    },
    "phpmyadmin": {
        "logo": "svg/phpmyadmin.svg",
        "name": "phpMyAdmin", "icon": "🗄️", "port": 8075, "cat": "PHP e bancos",
        "desc": "Gerencie os bancos do MariaDB pelo navegador: crie bancos, tabelas e importe .sql.",
        "install": GH + r'''command -v php >/dev/null || { echo "Instale antes: sudo apt-get install -y php-cli php-mysql"; exit 1; }
curl -fL -o "$DIR/pma.zip" "https://www.phpmyadmin.net/downloads/phpMyAdmin-latest-all-languages.zip"
unz "$DIR/pma.zip" "$DIR" && rm "$DIR/pma.zip"
rm -rf "$DIR/pma" && mv "$DIR"/phpMyAdmin-*-all-languages "$DIR/pma"
mkdir -p "$DIR/tmp"
S=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)
cat > "$DIR/pma/config.inc.php" <<EOF
<?php
\$cfg['blowfish_secret'] = '$S';
\$cfg['Servers'][1]['host'] = '127.0.0.1';
\$cfg['Servers'][1]['auth_type'] = 'cookie';
\$cfg['TempDir'] = '$DIR/tmp';
EOF''',
        "start": r'''export PHP_CLI_SERVER_WORKERS=4
exec php -S 0.0.0.0:8075 -t "$DIR/pma"''',
        "note": "Entre com o usuário painel e a senha que aparece no card do MariaDB. O MariaDB precisa estar rodando.",
    },
    "filebrowser": {
        "logo": "svg/file-browser.svg",
        "name": "File Browser", "icon": "📁", "port": 8081, "cat": "Arquivos",
        "desc": "Gerenciador de arquivos completo, com usuários e links de compartilhamento.",
        "install": r'curl -fL "https://github.com/filebrowser/filebrowser/releases/latest/download/linux-$ARCH-filebrowser.tar.gz" | tar xz -C "$DIR"',
        "start": r'''if [ -s "$DIR/senha.txt" ] && [ ! -f "$DIR/filebrowser.db" ]; then
  "$DIR/filebrowser" config init -d "$DIR/filebrowser.db" >/dev/null
  "$DIR/filebrowser" users add admin "$(cat "$DIR/senha.txt")" --perm.admin -d "$DIR/filebrowser.db" >/dev/null
fi
exec "$DIR/filebrowser" -a 0.0.0.0 -p 8081 -r "$HOME" -d "$DIR/filebrowser.db"''',
        "senha_livre": {"min": 12, "cmd": r'''[ -f "$DIR/filebrowser.db" ] && "$DIR/filebrowser" users update admin --password "$SENHA" -d "$DIR/filebrowser.db" >/dev/null'''},
        "note": "Usuário: admin. Aviso: o projeto foi arquivado e não recebe mais correções de segurança.",
        "senha_re": r"randomly generated password: (\S+)",
    },
    "syncthing": {
        "logo": "svg/syncthing.svg",
        "name": "Syncthing", "icon": "🔄", "port": 8384, "cat": "Arquivos",
        "desc": "Sincroniza pastas entre o celular, o PC e outros aparelhos.",
        "install": GH + r'''URL=$(gh_asset syncthing/syncthing "syncthing-linux-$ARCH2-v[^\"]*\.tar\.gz")
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
echo "Baixando $URL"
curl -fL "$URL" | tar xz -C "$DIR" --strip-components=1''',
        "start": r'exec "$DIR/syncthing" serve --no-browser --gui-address=0.0.0.0:8384 --home="$DIR/config"',
        "note": "Defina usuário e senha da interface em Ações → Configurações → GUI.",
    },
    "qbittorrent": {
        "logo": "svg/qbittorrent.svg",
        "name": "qBittorrent", "icon": "🧲", "port": 8090, "cat": "Downloads",
        "desc": "Baixe torrents pelo navegador, direto para o armazenamento do celular.",
        "install": r'''curl -fL -o "$DIR/qbittorrent-nox" "https://github.com/userdocs/qbittorrent-nox-static/releases/latest/download/$QARCH-qbittorrent-nox"
chmod +x "$DIR/qbittorrent-nox"''',
        "start": r'exec "$DIR/qbittorrent-nox" --webui-port=8090 --profile="$DIR" --confirm-legal-notice',
        "note": "Usuário: admin. Troque a senha temporária em Opções → Web UI.",
        "senha_re": r"temporary password is provided for this session: (\S+)",
    },
    "navidrome": {
        "logo": "svg/navidrome.svg",
        "name": "Navidrome", "icon": "🎵", "port": 4533, "cat": "Mídia",
        "desc": "Seu próprio Spotify: toca as músicas do celular em qualquer aparelho.",
        "install": GH + r'''URL=$(gh_asset navidrome/navidrome "navidrome_[^\"]*_linux_$ARCH\.tar\.gz")
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
echo "Baixando $URL"
curl -fL "$URL" | tar xz -C "$DIR"''',
        "start": r'''M="$HOME/Musicas"; [ -d /storage/internal/Music ] && M=/storage/internal/Music
mkdir -p "$M" "$DIR/data"
exec "$DIR/navidrome" --address 0.0.0.0 --port 4533 --datafolder "$DIR/data" --musicfolder "$M"''',
        "note": "Lê a pasta Music do celular. Na primeira vez, você cria o usuário administrador.",
    },
    "memos": {
        "logo": "png/memos.png",
        "name": "Memos", "icon": "📝", "port": 5230, "cat": "Produtividade",
        "desc": "Bloco de notas e lembretes no estilo de um feed, acessível de qualquer aparelho.",
        "install": GH + r'''URL=$(gh_asset usememos/memos "memos_[^\"]*_linux_$ARCH\.tar\.gz")
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
echo "Baixando $URL"
curl -fL "$URL" | tar xz -C "$DIR"''',
        "start": r'''mkdir -p "$DIR/data"
exec env MEMOS_MODE=prod MEMOS_PORT=5230 MEMOS_DATA="$DIR/data" "$DIR/memos"''',
        "note": "Na primeira vez, a conta criada vira a de administrador.",
    },
    "gitea": {
        "logo": "svg/gitea.svg",
        "name": "Gitea", "icon": "🍵", "port": 3001, "cat": "Desenvolvimento",
        "desc": "Seu próprio GitHub: guarde repositórios Git no celular.",
        "install": GH + r'''URL=$(gh_asset go-gitea/gitea "gitea-[0-9.]*-linux-$ARCH\"" | tr -d '"')
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
echo "Baixando $URL"
curl -fL -o "$DIR/gitea" "$URL"
chmod +x "$DIR/gitea"''',
        "start": r'''mkdir -p "$DIR/data"
export GITEA_WORK_DIR="$DIR/data"
exec "$DIR/gitea" web --port 3001''',
        "note": "Na primeira vez, deixe o banco como SQLite3 na tela de instalação.",
    },
    "adguard": {
        "logo": "svg/adguard-home.svg",
        "name": "AdGuard Home", "icon": "🛡️", "port": 3000, "cat": "Rede",
        "desc": "Bloqueador de anúncios e rastreadores por DNS.",
        # O .tar.gz traz ./AdGuardHome/AdGuardHome: o programa fica em $DIR/AdGuardHome/AdGuardHome.
        "install": r'''curl -fL "https://static.adguard.com/adguardhome/release/AdGuardHome_linux_$ARCH.tar.gz" | tar xz -C "$DIR"
test -x "$DIR/AdGuardHome/AdGuardHome"
mkdir -p "$DIR/data"''',
        # Sem root o AdGuard não passa da "primeira execução" (exige porta privilegiada),
        # então o painel cria a configuração inicial: usuário admin + DNS na porta 5353.
        "start": SENHA + r'''B="$DIR/AdGuardHome"; [ -d "$B" ] && B="$B/AdGuardHome"
C="$DIR/AdGuardHome.yaml"
if [ ! -s "$C" ]; then
  command -v php >/dev/null || { echo "Precisa do PHP para criar a senha (sudo apt install php-cli)"; exit 1; }
  H=$(php -r 'echo password_hash(trim(file_get_contents($argv[1])), PASSWORD_BCRYPT);' "$DIR/senha.txt" | sed 's/^\$2y\$/$2a$/')
  cat > "$C" <<EOF
http:
  address: 0.0.0.0:3000
users:
  - name: admin
    password: $H
dns:
  bind_hosts:
    - 0.0.0.0
  port: 5353
  upstream_dns:
    - https://8.8.8.8/dns-query
    - https://1.1.1.1/dns-query
EOF
  chmod 600 "$C"
fi
exec "$B" --no-check-update --no-permcheck -w "$DIR/data" -c "$C"''',
        "senha_livre": {"min": 8, "cmd": r'''C="$DIR/AdGuardHome.yaml"; [ -s "$C" ] || exit 0
H=$(php -r 'echo password_hash(getenv("SENHA"), PASSWORD_BCRYPT);' | sed 's/^\$2y\$/$2a$/')
H="$H" python3 - "$C" <<'EOF'
import os, re, sys
p = sys.argv[1]; s = open(p).read()
s2, n = re.subn(r"(?m)^(\s*password:\s*).*$", lambda m: m.group(1) + os.environ["H"], s, count=1)
if not n: sys.exit("usuário não encontrado no AdGuardHome.yaml")
open(p, "w").write(s2)
EOF'''},
        "note": "Entre com o usuário admin e a senha do card. O DNS fica na porta 5353: o Android sem root bloqueia a porta 53.",
    },
    "gotify": {
        "logo": "svg/gotify.svg",
        "name": "Gotify", "icon": "🔔", "port": 8070, "cat": "Notificações",
        "desc": "Servidor de notificações: receba avisos dos seus scripts e apps no celular.",
        "install": GH + r'''curl -fL -o "$DIR/dl.zip" "https://github.com/gotify/server/releases/latest/download/gotify-linux-$ARCH.zip"
unz "$DIR/dl.zip" "$DIR" && rm "$DIR/dl.zip"
mv "$DIR/gotify-linux-$ARCH" "$DIR/gotify" && chmod +x "$DIR/gotify"
mkdir -p "$DIR/data"''',
        "start": r'''export GOTIFY_SERVER_PORT=8070 GOTIFY_DATABASE_CONNECTION="$DIR/data/gotify.db"
export GOTIFY_UPLOADEDIMAGESDIR="$DIR/data/images" GOTIFY_PLUGINSDIR="$DIR/data/plugins"
exec "$DIR/gotify"''',
        "note": "Login inicial: admin / admin. Troque a senha depois de entrar.",
    },
    "ntfy": {
        "logo": "svg/ntfy.svg",
        "name": "ntfy", "icon": "📣", "port": 8071, "cat": "Notificações",
        "desc": "Notificações push simples: mande um aviso para o celular com um único comando.",
        "install": GH + r'''URL=$(gh_asset binwiederhier/ntfy "ntfy_[^\"]*_linux_$ARCH\.tar\.gz")
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
curl -fL "$URL" | tar xz -C "$DIR" --strip-components=1
touch "$DIR/server.yml"''',
        "start": r'exec "$DIR/ntfy" serve --config "$DIR/server.yml" --listen-http :8071 --cache-file "$DIR/cache.db"',
        "note": "Teste no terminal: curl -d 'Olá!' localhost:8071/teste",
    },
    "jellyfin": {
        "logo": "svg/jellyfin.svg",
        "name": "Jellyfin", "icon": "🎬", "port": 8096, "cat": "Mídia",
        "desc": "Seu Netflix caseiro: organize e assista seus filmes e séries na TV, no PC ou no celular.",
        "install": r'''J="https://repo.jellyfin.org/files/server/linux/latest-stable/$ARCH"
F=$(curl -fsSL "$J/" | grep -oE "jellyfin_[0-9.]+-$ARCH\.tar\.gz" | head -n1)
[ -n "$F" ] || { echo "Download do Jellyfin não encontrado"; exit 1; }
echo "Baixando $F"
curl -fL "$J/$F" | tar xz -C "$DIR" --strip-components=1
FF="https://repo.jellyfin.org/files/ffmpeg/linux/latest-7.x/$ARCH"
G=$(curl -fsSL "$FF/" | grep -oE "jellyfin-ffmpeg_[^\"]*_portable_linux$ARCH-gpl\.tar\.xz" | head -n1)
[ -n "$G" ] || { echo "Download do ffmpeg não encontrado"; exit 1; }
echo "Baixando $G"
mkdir -p "$DIR/ffmpeg"
curl -fL -o "$DIR/ff.tar.xz" "$FF/$G"
python3 -c "import tarfile,sys; tarfile.open(sys.argv[1]).extractall(sys.argv[2], filter='data')" "$DIR/ff.tar.xz" "$DIR/ffmpeg"
rm -f "$DIR/ff.tar.xz"
"$DIR/ffmpeg/ffmpeg" -hide_banner -version | head -n1''',
        "start": r'''mkdir -p "$DIR/data" "$DIR/cache" "$DIR/config" "$DIR/log"
exec "$DIR/jellyfin" --datadir "$DIR/data" --cachedir "$DIR/cache" --configdir "$DIR/config" \
  --logdir "$DIR/log" --webdir "$DIR/jellyfin-web" --ffmpeg "$DIR/ffmpeg/ffmpeg"''',
        "note": "Na primeira vez, crie seu usuário e adicione as pastas Movies ou Download do celular "
                "(/storage/internal/…). Apps do Jellyfin para TV e celular também funcionam.",
    },
    "kavita": {
        "logo": "svg/kavita.svg",
        "name": "Kavita", "icon": "📚", "port": 5000, "cat": "Mídia",
        "desc": "Biblioteca de livros, mangás e quadrinhos com leitor no navegador.",
        "install": r'curl -fL "https://github.com/Kareadita/Kavita/releases/latest/download/kavita-linux-$ARCH.tar.gz" | tar xz -C "$DIR" --strip-components=1',
        "start": r'''cd "$DIR"
export DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1
exec ./Kavita''',
        "note": "Na primeira vez, crie o administrador e adicione a pasta de livros do celular.",
    },
    "shiori": {
        "logo": "png/shiori.png",
        "name": "Shiori", "icon": "🔖", "port": 8072, "cat": "Produtividade",
        "desc": "Salve links e páginas para ler depois, com cópia offline.",
        "install": GH + r'''URL=$(gh_asset go-shiori/shiori "shiori_Linux_${QARCH}_[^\"]*\.tar\.gz")
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
curl -fL "$URL" | tar xz -C "$DIR"
mkdir -p "$DIR/data"''',
        "start": r'''export SHIORI_DIR="$DIR/data"
exec "$DIR/shiori" server --port 8072''',
        "note": "Login inicial: shiori / gopher.",
    },
    "vikunja": {
        "logo": "svg/vikunja.svg",
        "name": "Vikunja", "icon": "✅", "port": 3456, "cat": "Produtividade",
        "desc": "Lista de tarefas e projetos, com quadros estilo Kanban.",
        "install": GH + r'''URL=$(gh_asset go-vikunja/vikunja "vikunja-v[^\"]*-linux-$ARCH-full\.zip")
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
curl -fL -o "$DIR/dl.zip" "$URL"
unz "$DIR/dl.zip" "$DIR" && rm "$DIR/dl.zip"
rm -f "$DIR"/vikunja-v*.sha256
mv "$DIR"/vikunja-v*-linux-* "$DIR/vikunja" && chmod +x "$DIR/vikunja"
mkdir -p "$DIR/data/files"''',
        "start": r'''export VIKUNJA_SERVICE_INTERFACE=:3456 VIKUNJA_SERVICE_ROOTPATH="$DIR"
export VIKUNJA_DATABASE_TYPE=sqlite VIKUNJA_DATABASE_PATH="$DIR/data/vikunja.db" VIKUNJA_FILES_BASEPATH="$DIR/data/files"
exec "$DIR/vikunja"''',
        "note": "Crie sua conta na tela de cadastro.",
    },
    "glance": {
        "logo": "svg/glance.svg",
        "name": "Glance", "icon": "📰", "port": 8073, "cat": "Painéis",
        "desc": "Página de notícias e feeds: r/selfhosted, Hacker News, calendário e mais.",
        "install": r'curl -fL "https://github.com/glanceapp/glance/releases/latest/download/glance-linux-$ARCH.tar.gz" | tar xz -C "$DIR"' + "\n" + GLANCE_YML,
        "start": r'exec "$DIR/glance" --config "$DIR/glance.yml"',
        "note": "Edite ~/.painel/apps/glance/glance.yml para escolher seus feeds.",
    },
    "codeserver": {
        "logo": "svg/visual-studio-code.svg", "senha_livre": {"min": 8},
        "name": "VS Code", "icon": "💻", "port": 8443, "cat": "Desenvolvimento",
        "desc": "Editor de código VS Code no navegador (code-server), rodando no celular.",
        "install": GH + r'''URL=$(gh_asset coder/code-server "code-server-[0-9.]*-linux-$ARCH\.tar\.gz")
[ -n "$URL" ] || { echo "Download não encontrado"; exit 1; }
echo "Baixando $URL"
curl -fL "$URL" | tar xz -C "$DIR" --strip-components=1
"$DIR/bin/code-server" --version''',
        "start": r'''[ -s "$DIR/senha.txt" ] || head -c 12 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 12 > "$DIR/senha.txt"
export PASSWORD="$(cat "$DIR/senha.txt")"
exec "$DIR/bin/code-server" --bind-addr 0.0.0.0:8443 --auth password --disable-telemetry''',
        "note": "A senha aparece aqui no card depois que o app inicia.",
    },
}

def catalog():
    """Apps da loja + apps personalizados que o usuário adicionou."""
    apps = dict(APPS)
    for cid, c in load_config().get("custom_apps", {}).items():
        if c.get("php"):
            apps[cid] = {"name": c["name"], "icon": c.get("icon") or "🐘", "port": int(c["port"]),
                         "cat": "Sites PHP", "desc": "Pasta: " + c["php"], "install": "true",
                         "start": php_start(c["php"], int(c["port"])), "custom": True, "logo": "svg/php.svg",
                         "note": "Banco: 127.0.0.1, usuário painel (senha no card do MariaDB)."}
            continue
        apps[cid] = {"name": c["name"], "icon": c.get("icon") or "📦", "port": int(c["port"]),
                     "cat": "Personalizados", "desc": c.get("desc") or "App adicionado por você.",
                     "install": c.get("install") or "true", "start": c["start"], "note": "",
                     "custom": True}
    return apps


def php_start(rel, port):
    """Comando para servir uma pasta PHP. Projetos Laravel usam o 'artisan serve'."""
    pasta = shlex.quote(resolve(rel))
    return f'''cd {pasta} || exit 1
export PHP_CLI_SERVER_WORKERS=4
if [ -f artisan ] && [ -d public ]; then exec php artisan serve --host=0.0.0.0 --port={port}; fi
DOC=.; [ -f public/index.php ] && DOC=public
exec php -S 0.0.0.0:{port} -t "$DOC"'''


PHP_EXEMPLO = """<?php
$db = 'MariaDB desligado (inicie na aba Apps)';
try {
    $senha = @file_get_contents(getenv('HOME') . '/.painel/apps/mariadb/senha.txt');
    $pdo = new PDO('mysql:host=127.0.0.1;port=3306', 'painel', trim((string)$senha));
    $db = 'MariaDB ' . $pdo->query('select version()')->fetchColumn() . ' conectado ✅';
} catch (Throwable $e) {}
?><!doctype html><meta charset="utf-8"><title>Meu site PHP</title>
<body style="font-family:system-ui;background:#0f172a;color:#e2e8f0;padding:40px">
<h1>🐘 Funcionando!</h1>
<p>PHP <?= PHP_VERSION ?> no Galaxy S22 · <?= htmlspecialchars($db) ?></p>
<p>Troque este arquivo pelos arquivos do seu app: <code><?= htmlspecialchars(__DIR__) ?></code></p>
"""


def add_php_site(data):
    name = str(data.get("nome", "")).strip()[:40]
    rel = str(data.get("pasta", "")).strip().strip("/")
    if not name or not rel:
        raise ValueError("Preencha o nome e a pasta do site")
    try:
        port = int(data.get("porta"))
        assert 1024 < port < 65536
    except Exception:
        raise ValueError("Use uma porta entre 1025 e 65535")
    if any(a["port"] == port for a in catalog().values()):
        raise ValueError(f"A porta {port} já é usada por outro app")
    full = resolve(rel)
    if not os.path.isdir(full):
        os.makedirs(full)
        with open(os.path.join(full, "index.php"), "w") as f:
            f.write(PHP_EXEMPLO)
    cid = "custom-" + secrets.token_hex(4)
    app = {"name": name, "icon": str(data.get("icone", "")).strip()[:8] or "🐘", "port": port, "php": rel}
    update_config(lambda cfg: cfg.setdefault("custom_apps", {}).__setitem__(cid, app))
    os.makedirs(app_dir(cid), exist_ok=True)
    open(os.path.join(app_dir(cid), ".instalado"), "w").close()
    start_app(cid)
    return cid


def add_custom_app(data):
    name = str(data.get("nome", "")).strip()[:40]
    start = str(data.get("iniciar", "")).strip()
    if not name or not start:
        raise ValueError("Preencha o nome e o comando para iniciar")
    try:
        port = int(data.get("porta"))
        assert 1024 < port < 65536
    except Exception:
        raise ValueError("Use uma porta entre 1025 e 65535")
    cid = "custom-" + secrets.token_hex(4)
    app = {"name": name, "icon": str(data.get("icone", "")).strip()[:8] or "📦", "port": port,
           "desc": str(data.get("desc", "")).strip()[:200],
           "install": str(data.get("instalar", "")).strip(), "start": start}
    update_config(lambda cfg: cfg.setdefault("custom_apps", {}).__setitem__(cid, app))
    return cid


def set_app_password(i, senha):
    """Grava a senha escolhida pelo usuário e aplica no app (reinicia se estava rodando)."""
    a = catalog().get(i)
    regra = (a or {}).get("senha_livre")
    if not regra:
        raise ValueError("Esse app não deixa trocar a senha pelo painel")
    senha = str(senha or "")
    if len(senha) < regra["min"]:
        raise ValueError(f"A senha precisa ter pelo menos {regra['min']} caracteres")
    if len(senha) > 128 or re.search(r"""[\s'"\\`$]""", senha):
        raise ValueError("Não use espaços, aspas, barra invertida, crase nem $ na senha")
    d = app_dir(i)
    os.makedirs(d, exist_ok=True)
    rodando = bool(app_pid(i))
    if rodando:
        stop_app(i, remember=False)
    if regra.get("cmd") and is_installed(i):
        env = app_env(i)
        env["SENHA"] = senha
        r = subprocess.run(["bash", "-c", regra["cmd"]], cwd=d, env=env, capture_output=True, timeout=60)
        if r.returncode != 0:
            if rodando:
                start_app(i, remember=False)
            raise ValueError("Não consegui trocar a senha: " + r.stderr.decode("utf-8", "replace")[-200:])
    with open(os.path.join(d, "senha.txt"), "w") as f:
        f.write(senha)
    os.chmod(os.path.join(d, "senha.txt"), 0o600)
    if rodando:
        start_app(i, remember=False)


def remove_custom_app(cid):
    if not cid.startswith("custom-"):
        raise ValueError("Só dá para remover apps personalizados")
    uninstall_app(cid)
    update_config(lambda cfg: cfg.get("custom_apps", {}).pop(cid, None))


PROCS = {}
INSTALLING = set()
APP_LOCK = threading.Lock()
ARCH_MAP = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64",
            "armv7l": "armv7", "armv8l": "armv7"}
QARCH_MAP = {"arm64": "aarch64", "amd64": "x86_64", "armv7": "armv7"}


def app_dir(i):
    return os.path.join(APPS_DIR, i)


def app_env(i):
    env = dict(os.environ)
    arch = ARCH_MAP.get(platform.machine().lower(), "arm64")
    env.update({"DIR": app_dir(i), "HOME": HOME, "ARCH": arch,
                "PAINEL_DIR": os.path.dirname(os.path.abspath(__file__)),
                "ARCH2": "arm" if arch == "armv7" else arch, "QARCH": QARCH_MAP[arch]})
    return env


def is_installed(i):
    return os.path.exists(os.path.join(app_dir(i), ".instalado"))


def boot_time():
    """Hora em que o celular ligou (o /proc/uptime do UserLAnd é fixo, então usa o relógio do kernel)."""
    return time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)


def app_pid(i):
    p = PROCS.get(i)
    if p is not None:
        return p.pid if p.poll() is None else None
    txt = read_file(os.path.join(app_dir(i), "pid"))
    if not txt or not txt.isdigit():
        return None
    pid = int(txt)
    try:
        os.kill(pid, 0)
        # O número pode ter sido reaproveitado por outro programa depois de reiniciar o celular:
        # todo app é líder da própria sessão, e o arquivo tem que ser posterior ao boot.
        if os.getsid(pid) != pid or os.path.getmtime(os.path.join(app_dir(i), "pid")) < boot_time() - 30:
            return None
    except OSError:
        return None
    stat = read_file(f"/proc/{pid}/stat")
    if stat and ") Z " in stat:
        return None
    return pid


def set_auto(i, on):
    def apply(cfg):
        auto = set(cfg.get("auto", []))
        (auto.add if on else auto.discard)(i)
        cfg["auto"] = sorted(auto)
    update_config(apply)


def start_app(i, remember=True):
    for dep in catalog().get(i, {}).get("precisa", []):  # ex.: Nextcloud liga o MariaDB antes
        if is_installed(dep) and not app_pid(dep):
            start_app(dep, remember)
    with APP_LOCK:
        if app_pid(i) or not is_installed(i):
            return
        d = app_dir(i)
        log = open(os.path.join(d, "app.log"), "ab")
        log.write(f"\n--- iniciado em {time.ctime()} ---\n".encode())
        log.flush()
        p = subprocess.Popen(["bash", "-c", catalog()[i]["start"]], cwd=d, env=app_env(i),
                             stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        log.close()
        PROCS[i] = p
        with open(os.path.join(d, "pid"), "w") as f:
            f.write(str(p.pid))
    if remember:
        set_auto(i, True)


def stop_app(i, remember=True):
    pid = app_pid(i)
    if pid:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(50):
            if not app_pid(i):
                break
            time.sleep(0.1)
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
    PROCS.pop(i, None)
    if remember:
        set_auto(i, False)


PCT_RE = re.compile(rb"(\d{1,3}(?:[.,]\d)?)\s*%")


def install_progress(i):
    """Último percentual que o curl escreveu no log de instalação (0-100), ou None."""
    p = os.path.join(app_dir(i), "install.log")
    try:
        with open(p, "rb") as f:
            f.seek(max(0, os.path.getsize(p) - 4000))
            found = PCT_RE.findall(f.read())
    except OSError:
        return None
    if not found:
        return None
    return min(100.0, float(found[-1].replace(b",", b".")))


def clean_log(text):
    # o curl redesenha a barra com \r: mantém só o último estado de cada linha
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))


def install_app(i):
    with APP_LOCK:
        if i in INSTALLING or is_installed(i):
            return
        INSTALLING.add(i)

    def run():
        try:
            d = app_dir(i)
            os.makedirs(d, exist_ok=True)
            # faz todo download do curl mostrar a barra "###  45.3%", que o painel sabe ler
            curl_home = os.path.join(d, ".curl")
            os.makedirs(curl_home, exist_ok=True)
            with open(os.path.join(curl_home, ".curlrc"), "w") as f:
                f.write("progress-bar\n")
            env = app_env(i)
            env["CURL_HOME"] = curl_home
            with open(os.path.join(d, "install.log"), "wb") as log:
                r = subprocess.run(["bash", "-c", "set -eo pipefail\n" + catalog()[i]["install"]],
                                   cwd=d, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL)
                log.write(f"\n--- terminou com código {r.returncode} ---\n".encode())
            if r.returncode == 0:
                open(os.path.join(d, ".instalado"), "w").close()
        finally:
            INSTALLING.discard(i)
    threading.Thread(target=run, daemon=True).start()


def uninstall_app(i):
    stop_app(i)
    shutil.rmtree(app_dir(i), ignore_errors=True)


def app_password(i, a):
    """Senha do app: arquivo senha.txt, ou a senha inicial que o app escreveu no log."""
    s = read_file(os.path.join(app_dir(i), "senha.txt"))
    if s or not a.get("senha_re"):
        return s
    try:
        with open(os.path.join(app_dir(i), "app.log"), "rb") as f:
            found = re.findall(a["senha_re"], f.read().decode("utf-8", "replace"))
        return found[-1] if found else None
    except OSError:
        return None


# ---------------------------------------------------------------- senhas esquecidas
# Apps que guardam os próprios usuários. O painel redefine a senha direto no app,
# depois de confirmar a senha principal do painel.

def _nc_occ(args, env_extra=None, timeout=120):
    """Roda o occ do Nextcloud; liga o MariaDB antes, se preciso, e espera ele aceitar conexões."""
    d = os.path.join(app_dir("nextcloud"), "nextcloud")
    if is_installed("mariadb") and not app_pid("mariadb"):
        start_app("mariadb", remember=False)
    env = dict(os.environ, **(env_extra or {}))
    fim = time.time() + 60
    while True:
        r = subprocess.run(["php", "occ", "--no-interaction", *args], cwd=d, env=env,
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0 or "Connection refused" not in (r.stdout + r.stderr) or time.time() > fim:
            return r
        time.sleep(3)


def _sqlite(caminho):
    import sqlite3
    if not os.path.exists(caminho):
        raise ValueError("Banco de dados do app não encontrado. Abra o app uma vez primeiro.")
    return sqlite3.connect(caminho, timeout=15)


JF_DB = lambda: os.path.join(app_dir("jellyfin"), "data", "data", "jellyfin.db")
ND_DB = lambda: os.path.join(app_dir("navidrome"), "data", "navidrome.db")


def _jf_hash(senha):
    sal = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha512", senha.encode(), sal, 210000, 64)
    return f"$PBKDF2-SHA512$iterations=210000${sal.hex().upper()}${h.hex().upper()}"


def _nd_set(usuario, senha):
    """O Navidrome só aceita a senha nova digitada num terminal: simula um com pty."""
    import pty
    import select
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.chdir(app_dir("navidrome"))
            os.execv("./navidrome", ["navidrome", "user", "edit", "-u", usuario, "--set-password",
                                     "--datafolder", os.path.join(app_dir("navidrome"), "data"), "-n", "-l", "error"])
        finally:
            os._exit(127)
    out, enviados, t0 = b"", 0, time.time()
    try:
        while time.time() - t0 < 60:
            r, _, _ = select.select([fd], [], [], 0.5)
            if not r:
                continue
            try:
                d = os.read(fd, 4096)
            except OSError:
                break
            if not d:
                break
            out += d
            if enviados < 2 and out.lower().count(b"password") > enviados:
                time.sleep(0.2)
                os.write(fd, senha.encode() + b"\n")
                enviados += 1
    finally:
        _, st = os.waitpid(pid, 0)
        os.close(fd)
    if os.waitstatus_to_exitcode(st) != 0 or enviados < 2:
        msg = out.decode(errors="replace").replace(senha, "***").strip().splitlines()
        raise ValueError("O Navidrome recusou: " + (msg[-1] if msg else "erro desconhecido"))


def _parado_durante(i, fn):
    """Para o app (sem tirar do início automático), roda fn e liga de novo se estava ligado."""
    rodando = bool(app_pid(i))
    if rodando:
        stop_app(i, remember=False)
    try:
        return fn()
    finally:
        if rodando:
            start_app(i, remember=False)


def _nc_listar():
    r = _nc_occ(["user:list", "--output=json"])
    if r.returncode != 0:
        raise ValueError("O Nextcloud não respondeu: " + (r.stderr or r.stdout).strip().splitlines()[0][:200])
    return sorted(json.loads(r.stdout or "{}").keys())


def _nc_trocar(u, senha):
    r = _nc_occ(["user:resetpassword", "--password-from-env", u], {"OC_PASS": senha})
    if r.returncode != 0:
        txt = re.sub(r"\s+", " ", (r.stdout + " " + r.stderr)).strip()
        raise ValueError("O Nextcloud recusou a senha: " + txt[:240])


def _jf_listar():
    with _sqlite(JF_DB()) as c:
        return [r[0] for r in c.execute("SELECT Username FROM Users ORDER BY Username")]


def _jf_trocar(u, senha):
    def aplicar():
        with _sqlite(JF_DB()) as c:
            n = c.execute("UPDATE Users SET Password=?, InvalidLoginAttemptCount=0 WHERE Username=?",
                          (_jf_hash(senha), u)).rowcount
        if not n:
            raise ValueError("Usuário não encontrado no Jellyfin")
    _parado_durante("jellyfin", aplicar)


def _nd_listar():
    with _sqlite(ND_DB()) as c:
        return [r[0] for r in c.execute("SELECT user_name FROM user ORDER BY user_name")]


def _nd_trocar(u, senha):
    _parado_durante("navidrome", lambda: _nd_set(u, senha))


CONTAS = {
    "nextcloud": {"listar": _nc_listar, "trocar": _nc_trocar, "min": 10},
    "jellyfin": {"listar": _jf_listar, "trocar": _jf_trocar, "min": 6},
    "navidrome": {"listar": _nd_listar, "trocar": _nd_trocar, "min": 6},
}
CONTAS_LOCK = threading.Lock()


def app_contas(i):
    if i not in CONTAS or not is_installed(i):
        raise ValueError("Esse app não tem redefinição de senha pelo painel")
    return {"usuarios": CONTAS[i]["listar"](), "min": CONTAS[i]["min"]}


def redefinir_senha(i, usuario, senha, senha_painel):
    if not check_pw(str(senha_painel or "")):
        time.sleep(1)
        raise ValueError("A senha do painel está errada")
    if i not in CONTAS or not is_installed(i):
        raise ValueError("Esse app não tem redefinição de senha pelo painel")
    senha, usuario = str(senha or ""), str(usuario or "")
    if len(senha) < CONTAS[i]["min"] or len(senha) > 128:
        raise ValueError(f"A senha nova precisa ter de {CONTAS[i]['min']} a 128 caracteres")
    if any(ord(ch) < 32 for ch in senha):
        raise ValueError("A senha não pode ter quebras de linha nem caracteres de controle")
    with CONTAS_LOCK:
        if usuario not in CONTAS[i]["listar"]():
            raise ValueError("Usuário não encontrado")
        CONTAS[i]["trocar"](usuario, senha)


_MON = {"t": 0.0, "ticks": {}}
_MON_LOCK = threading.Lock()


def monitor():
    """Memória e CPU de cada app, somando todos os processos da sessão dele
    (cada app é iniciado com start_new_session, então o id da sessão = pid)."""
    tck, pg = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    by = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        st = read_file(f"/proc/{d}/stat")
        if not st or ")" not in st:
            continue
        f = st.rsplit(")", 1)[1].split()
        try:
            sid, ticks, rss = int(f[3]), int(f[11]) + int(f[12]), int(f[21]) * pg
        except (ValueError, IndexError):
            continue
        a = by.setdefault(sid, [0, 0, 0])
        a[0] += rss
        a[1] += ticks
        a[2] += 1
    with _MON_LOCK:
        now = time.time()
        dt = now - _MON["t"] if _MON["t"] else 0
        old = _MON["ticks"]
        _MON["t"], _MON["ticks"] = now, {k: v[1] for k, v in by.items()}
    ncpu = os.cpu_count() or 1

    def uso(sid):
        m = by.get(sid, [0, 0, 0])
        cpu = None
        if dt > 0.2 and sid in old and sid in by:
            cpu = round(max(0.0, (m[1] - old[sid]) / tck / dt * 100 / ncpu), 1)
        return {"mem": m[0], "cpu": cpu, "procs": m[2]}

    apps, parados = [], []
    for i, a in catalog().items():
        if not is_installed(i):
            continue
        base = {"id": i, "name": a["name"], "icon": a["icon"], "logo": a.get("logo"),
                "port": a["port"], "web": not a.get("sem_web")}
        pid = app_pid(i)
        if pid:
            apps.append({**base, **uso(pid)})
        else:
            parados.append(base)
    apps.sort(key=lambda x: -x["mem"])
    return {"apps": apps, "parados": parados, "painel": uso(os.getsid(0)),
            "mem": system_status().get("mem")}


def apps_status():
    out = []
    for i, a in catalog().items():
        inst = is_installed(i)
        failed = (not inst and i not in INSTALLING
                  and os.path.exists(os.path.join(app_dir(i), "install.log")))
        out.append({"id": i, "name": a["name"], "icon": a["icon"], "desc": a["desc"],
                    "cat": a["cat"], "port": a["port"], "note": a["note"], "installed": inst,
                    "installing": i in INSTALLING, "failed": failed,
                    "progress": install_progress(i) if i in INSTALLING else None,
                    "custom": a.get("custom", False), "logo": a.get("logo"),
                    "docker": a.get("docker"), "https": a.get("https", False),
                    "web": not a.get("sem_web"),
                    "senha_min": (a.get("senha_livre") or {}).get("min"), "contas": i in CONTAS,
                    "senha": app_password(i, a) if inst else None,
                    "running": bool(inst and app_pid(i))})
    return out


def app_log(i):
    d = app_dir(i)
    for name in ("app.log", "install.log"):
        p = os.path.join(d, name)
        if os.path.exists(p) and (name == "install.log" or is_installed(i)):
            with open(p, "rb") as f:
                f.seek(max(0, os.path.getsize(p) - 16000))
                return clean_log(f.read().decode("utf-8", "replace"))
    return "(sem log ainda)"

# ---------------------------------------------------------------- loja Umbrel

UMBREL_REPO = "getumbrel/umbrel-apps"
UMBREL_CACHE = os.path.join(BASE, "umbrel.json")
UMBREL_BUNDLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "umbrel.json")
UMBREL_STATE = {"loading": False, "erro": None, "feitos": 0, "total": 0}
# app do Umbrel -> app do CellOS que roda sem Docker
UMBREL_MAP = {"syncthing": "syncthing", "navidrome": "navidrome", "memos": "memos", "gitea": "gitea",
              "adguard-home": "adguard", "code-server": "codeserver", "file-browser": "filebrowser",
              "qbittorrent": "qbittorrent", "ntfy": "ntfy", "vikunja": "vikunja"}


def parse_umbrel_yml(text):
    """Lê só as chaves de primeiro nível do umbrel-app.yml (sem precisar de biblioteca YAML)."""
    out, lines, i = {}, text.splitlines(), 0
    while i < len(lines):
        m = re.match(r"^([A-Za-z]\w*):\s*(.*)$", lines[i])
        i += 1
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if v in (">-", ">", "|", "|-", ">+", "|+"):
            block = []
            while i < len(lines) and (lines[i].startswith(" ") or not lines[i].strip()):
                block.append(lines[i].strip())
                i += 1
            paras, cur = [], []
            for b in block:
                if b:
                    cur.append(b)
                elif cur:
                    paras.append(" ".join(cur))
                    cur = []
            if cur:
                paras.append(" ".join(cur))
            out[k] = "\n\n".join(paras)
            continue
        if v == "" and i < len(lines) and re.match(r"^\s+- ", lines[i]):
            items = []
            while i < len(lines) and re.match(r"^\s+- ", lines[i]):
                items.append(lines[i].split("- ", 1)[1].strip().strip("\"'"))
                i += 1
            out[k] = items
            continue
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k] = v
    return out


def _http_get(url, timeout=30):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "cellos"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_umbrel_catalog(progress=None):
    from concurrent.futures import ThreadPoolExecutor
    tree = json.loads(_http_get(f"https://api.github.com/repos/{UMBREL_REPO}/git/trees/master"))
    ids = [t["path"] for t in tree["tree"] if t["type"] == "tree" and not t["path"].startswith(".")]
    done = [0]

    def one(app_id):
        try:
            raw = _http_get(f"https://raw.githubusercontent.com/{UMBREL_REPO}/master/{app_id}/umbrel-app.yml")
            y = parse_umbrel_yml(raw.decode("utf-8", "replace"))
        except Exception:
            y = None
        done[0] += 1
        if progress:
            progress(done[0], len(ids))
        if not y or not y.get("name"):
            return None
        return {"id": y.get("id") or app_id, "name": y["name"], "tagline": y.get("tagline", ""),
                "category": y.get("category", "outros"), "description": y.get("description", "")[:1500],
                "developer": y.get("developer", ""), "website": y.get("website", ""),
                "gallery": [g for g in y.get("gallery", []) if isinstance(g, str)][:5]
                if isinstance(y.get("gallery"), list) else []}

    with ThreadPoolExecutor(max_workers=16) as ex:
        apps = [a for a in ex.map(one, ids) if a]
    apps.sort(key=lambda a: a["name"].lower())
    return {"updated": time.time(), "apps": apps}


def umbrel_catalog():
    for p in (UMBREL_CACHE, UMBREL_BUNDLED):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            continue
    return None


def refresh_umbrel():
    if UMBREL_STATE["loading"]:
        return
    UMBREL_STATE.update(loading=True, erro=None, feitos=0, total=0)

    def run():
        try:
            data = fetch_umbrel_catalog(lambda d, t: UMBREL_STATE.update(feitos=d, total=t))
            os.makedirs(BASE, exist_ok=True)
            with open(UMBREL_CACHE + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(UMBREL_CACHE + ".tmp", UMBREL_CACHE)
        except Exception as e:
            UMBREL_STATE["erro"] = f"Não consegui baixar o catálogo: {e}"
        finally:
            UMBREL_STATE["loading"] = False
    threading.Thread(target=run, daemon=True).start()


def umbrel_response():
    cat = umbrel_catalog()
    if cat is None and not UMBREL_STATE["loading"] and not UMBREL_STATE["erro"]:
        refresh_umbrel()
    return {"catalogo": cat, "mapa": UMBREL_MAP, **UMBREL_STATE}

# ---------------------------------------------------------------- terminal

TERMS = {}
TERM_BUF = 256 * 1024


class Term:
    def __init__(self):
        import pty
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(HOME)
                env = dict(os.environ, TERM="xterm-256color", HOME=HOME)
                shell = shutil.which("bash") or "/bin/sh"
                os.execvpe(shell, [shell, "-l"], env)
            finally:
                os._exit(1)
        self.pid, self.fd = pid, fd
        self.buf = bytearray()
        self.base = 0
        self.alive = True
        self.last = time.time()
        self.cond = threading.Condition()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while True:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                data = b""
            with self.cond:
                if not data:
                    self.alive = False
                    self.cond.notify_all()
                    break
                self.buf += data
                if len(self.buf) > TERM_BUF:
                    cut = len(self.buf) - TERM_BUF
                    del self.buf[:cut]
                    self.base += cut
                self.cond.notify_all()
        try:
            os.waitpid(self.pid, 0)
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass

    def read(self, pos, timeout=25):
        self.last = time.time()
        with self.cond:
            self.cond.wait_for(lambda: self.base + len(self.buf) > pos or not self.alive, timeout)
            pos = max(pos, self.base)
            data = bytes(self.buf[pos - self.base:])
            return data, self.base + len(self.buf), self.alive

    def write(self, data):
        self.last = time.time()
        if self.alive:
            os.write(self.fd, data)

    def resize(self, cols, rows):
        import fcntl
        import struct
        import termios
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def kill(self):
        try:
            os.kill(self.pid, signal.SIGHUP)
        except OSError:
            pass


def get_term(tid):
    t = TERMS.get(tid or "")
    if not t:
        raise LookupError("Terminal não encontrado")
    return t


def term_sweeper():
    while True:
        time.sleep(60)
        now = time.time()
        for tid, t in list(TERMS.items()):
            if not t.alive and now - t.last > 60:
                TERMS.pop(tid, None)
            elif now - t.last > 3 * 3600:
                t.kill()

# ---------------------------------------------------------------- web

SESSIONS = {}
DEFAULT_UI = {"tema": "escuro", "fundo": "preset:0", "cidade": None, "links": [], "ordem": [], "nome": ""}


def get_ui():
    ui = dict(DEFAULT_UI)
    ui.update(load_config().get("ui", {}))
    return ui


class Handler(BaseHTTPRequestHandler):
    server_version = "CellOS"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- utilidades
    def send_bytes(self, body, ctype, code=200, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, code=200, headers=None):
        self.send_bytes(json.dumps(data).encode(), "application/json; charset=utf-8", code, headers)

    def read_body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("Arquivo ou requisição grande demais")
        return self.rfile.read(n)

    def body_json(self):
        return json.loads(self.read_body(1_000_000) or b"{}")

    def session(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sessao" and SESSIONS.get(v, 0) > time.time():
                return v
        return None

    def parsed(self):
        u = urllib.parse.urlparse(self.path)
        return u.path, {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}

    def fail(self, e):
        # o corpo da requisição pode não ter sido lido: fecha a conexão para não embaralhar a próxima
        self.close_connection = True
        if isinstance(e, (BrokenPipeError, ConnectionResetError)):
            return
        if isinstance(e, LookupError):
            code, msg = 404, str(e)
        elif isinstance(e, (PermissionError, ValueError, OSError)):
            code, msg = 400, getattr(e, "strerror", None) or str(e)
        else:
            code, msg = 500, f"Erro: {e}"
        try:
            self.send_json({"erro": msg}, code)
        except Exception:
            self.close_connection = True

    # -- rotas
    def do_GET(self):
        path, q = self.parsed()
        try:
            if path == "/":
                return self.send_bytes((APP_HTML if self.session() else LOGIN_HTML).encode(),
                                       "text/html; charset=utf-8")
            if not self.session():
                return self.send_json({"erro": "Faça login"}, 401)
            if path == "/api/status":
                return self.send_json({"sistema": system_status(), "apps": apps_status(),
                                       "auto": load_config().get("auto", [])})
            if path == "/api/ui":
                return self.send_json(get_ui())
            if path == "/api/apps/contas":
                return self.send_json(app_contas(q.get("id", "")))
            if path == "/api/monitor":
                return self.send_json(monitor())
            if path == "/api/umbrel":
                return self.send_json(umbrel_response())
            if path == "/api/wallpaper":
                if not os.path.exists(WALLPAPER):
                    raise LookupError("Sem papel de parede")
                return self.send_file(WALLPAPER, False)
            if path == "/api/files":
                return self.send_json(list_dir(q.get("path")))
            if path == "/api/download":
                return self.send_file(resolve(q.get("path")), True)
            if path == "/api/raw":
                return self.send_file(resolve(q.get("path")), False)
            if path == "/api/apps/log":
                if q.get("id") not in catalog():
                    raise ValueError("App desconhecido")
                return self.send_json({"log": app_log(q["id"])})
            if path == "/api/term/read":
                data, pos, alive = get_term(q.get("id")).read(int(q.get("pos") or 0))
                return self.send_json({"data": base64.b64encode(data).decode(), "pos": pos,
                                       "alive": alive})
            self.send_json({"erro": "Não encontrado"}, 404)
        except Exception as e:
            self.fail(e)

    def do_POST(self):
        path, q = self.parsed()
        try:
            if path == "/api/login":
                pw = self.body_json().get("senha", "")
                if not check_pw(pw):
                    time.sleep(1.5)
                    return self.send_json({"erro": "Senha incorreta"}, 403)
                tok = secrets.token_urlsafe(32)
                SESSIONS[tok] = time.time() + SESSION_DAYS * 86400
                cookie = f"sessao={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_DAYS * 86400}"
                return self.send_json({"ok": True}, headers={"Set-Cookie": cookie})
            tok = self.session()
            if not tok:
                self.close_connection = True
                return self.send_json({"erro": "Faça login"}, 401)
            if path == "/api/logout":
                SESSIONS.pop(tok, None)
                return self.send_json({"ok": True}, headers={"Set-Cookie": "sessao=; Path=/; Max-Age=0"})
            if path == "/api/upload":
                return self.upload(resolve(q.get("path")), safe_name(q.get("name")))
            if path == "/api/wallpaper":
                data = self.read_body(25 * 1024 * 1024)
                os.makedirs(BASE, exist_ok=True)
                with open(WALLPAPER, "wb") as f:
                    f.write(data)
                return self.send_json({"ok": True})
            data = self.body_json()
            result = {"ok": True}
            if path == "/api/ui":
                if len(json.dumps(data)) > 100_000:
                    raise ValueError("Configuração grande demais")
                clean = {k: data[k] for k in DEFAULT_UI if k in data}
                update_config(lambda cfg: cfg.__setitem__("ui", {**cfg.get("ui", {}), **clean}))
            elif path == "/api/mkdir":
                os.mkdir(os.path.join(resolve(data.get("path")), safe_name(data.get("name"))))
            elif path == "/api/rename":
                src = resolve(data.get("path"))
                dst = os.path.join(os.path.dirname(src), safe_name(data.get("name")))
                if os.path.exists(dst):
                    raise ValueError("Já existe um item com esse nome")
                os.rename(src, dst)
            elif path == "/api/delete":
                target = resolve(data.get("path"))
                if target in [os.path.realpath(p) for p in storage_roots().values()]:
                    raise PermissionError("Não dá para apagar uma pasta raiz")
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target)
                else:
                    os.remove(target)
            elif path == "/api/apps":
                i, action = data.get("id"), data.get("acao")
                if i not in catalog():
                    raise ValueError("App desconhecido")
                fn = {"instalar": install_app, "iniciar": start_app, "parar": stop_app,
                      "desinstalar": uninstall_app}.get(action)
                if not fn:
                    raise ValueError("Ação inválida")
                fn(i)
            elif path == "/api/umbrel/atualizar":
                refresh_umbrel()
            elif path == "/api/apps/custom":
                result = {"id": add_custom_app(data)}
            elif path == "/api/apps/redefinir":
                redefinir_senha(data.get("id"), data.get("usuario"), data.get("senha"), data.get("painel"))
            elif path == "/api/apps/senha":
                set_app_password(str(data.get("id", "")), data.get("senha"))
            elif path == "/api/apps/php":
                result = {"id": add_php_site(data)}
            elif path == "/api/apps/custom/remove":
                remove_custom_app(str(data.get("id", "")))
            elif path == "/api/term/open":
                try:
                    t = Term()
                except ImportError:
                    raise ValueError("O terminal só funciona no Linux")
                tid = secrets.token_urlsafe(12)
                TERMS[tid] = t
                result = {"id": tid}
            elif path == "/api/term/write":
                get_term(data.get("id")).write(str(data.get("data", "")).encode())
            elif path == "/api/term/resize":
                get_term(data.get("id")).resize(int(data.get("cols", 80)), int(data.get("rows", 24)))
            elif path == "/api/term/close":
                get_term(data.get("id")).kill()
            else:
                return self.send_json({"erro": "Não encontrado"}, 404)
            self.send_json(result)
        except Exception as e:
            self.fail(e)

    def send_file(self, full, attach):
        if os.path.isdir(full):
            raise ValueError("Escolha um arquivo")
        size = os.path.getsize(full)
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes=") and size > 0:
            a, _, b = rng[6:].split(",")[0].strip().partition("-")
            try:
                if a:
                    start, end = int(a), (int(b) if b else size - 1)
                else:
                    start = max(0, size - int(b))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            except ValueError:
                start, end = 0, size - 1
        length = max(0, end - start + 1)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        name = urllib.parse.quote(os.path.basename(full))
        kind = "attachment" if attach else "inline"
        self.send_header("Content-Disposition", f"{kind}; filename*=UTF-8''{name}")
        self.end_headers()
        with open(full, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(remaining, 256 * 1024))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def upload(self, folder, name):
        if not os.path.isdir(folder):
            raise ValueError("Pasta de destino inválida")
        remaining = int(self.headers.get("Content-Length") or 0)
        dest = os.path.join(folder, name)
        tmp = dest + ".enviando"
        with open(tmp, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 256 * 1024))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        if remaining > 0:
            os.remove(tmp)
            raise ValueError("Envio interrompido")
        os.replace(tmp, dest)
        self.send_json({"ok": True})

# ---------------------------------------------------------------- páginas

STYLE = r"""
*{box-sizing:border-box}
:root{--bg:#0a111a;--card:rgba(19,27,39,.62);--line:rgba(255,255,255,.08);--text:#f1f5f9;--muted:rgba(203,213,225,.7);
--btn:rgba(255,255,255,.07);--btnh:rgba(255,255,255,.13);--input:rgba(15,23,42,.65);--acc:#4f6ef7;--acch:#6366f1;
--dan:rgba(244,63,94,.28);--danh:rgba(244,63,94,.45);--ok:rgba(16,185,129,.22);--well:rgba(2,6,23,.4)}
body.claro{--card:rgba(255,255,255,.78);--line:rgba(0,0,0,.08);--text:#1b2233;--muted:rgba(27,34,51,.6);
--btn:#e3e8f2;--btnh:#d3dbea;--input:#fff;--dan:#f3c4cb;--danh:#eeb0ba;--ok:#c9f0d5;--well:rgba(255,255,255,.6)}
body{margin:0;font-family:"Plus Jakarta Sans",Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:var(--text);min-height:100vh;
background:var(--bg);background-size:cover;background-position:center;background-attachment:fixed;-webkit-font-smoothing:antialiased}
a{color:inherit}button{font:inherit;cursor:pointer;border:0;border-radius:12px;padding:8px 14px;background:var(--btn);color:var(--text);transition:background .2s,transform .1s}
button:active{transform:scale(.97)}
button:hover{background:var(--btnh)}button.pri{background:linear-gradient(90deg,#0ea5e9,#4f46e5);color:#fff}button.pri:hover{background:linear-gradient(90deg,#38bdf8,#6366f1)}
button.dan{background:var(--dan)}button.dan:hover{background:var(--danh)}
textarea{font:13px "JetBrains Mono",Menlo,Consolas,monospace;padding:10px 12px;border-radius:12px;border:1px solid var(--line);background:var(--input);color:var(--text);resize:vertical}
input,select{font:inherit;padding:10px 12px;border-radius:12px;border:1px solid var(--line);background:var(--input);color:var(--text);outline:none}
input:focus,textarea:focus{border-color:rgba(56,189,248,.5);box-shadow:0 0 0 3px rgba(56,189,248,.15)}
.card{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:20px;backdrop-filter:blur(22px) saturate(140%);
-webkit-backdrop-filter:blur(22px) saturate(140%);box-shadow:0 10px 30px -10px rgba(0,0,0,.45),inset 0 1px 0 rgba(255,255,255,.06);
transition:background .25s,border-color .25s,transform .25s,box-shadow .25s}
.card:hover{border-color:rgba(255,255,255,.15)}
::-webkit-scrollbar{width:6px;height:6px}::-webkit-scrollbar-thumb{background:rgba(148,163,184,.3);border-radius:9px}
"""

LOGIN_HTML = r"""<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>CellOS</title>
<style>""" + STYLE + r"""
body{background:radial-gradient(circle at 15% 15%,#133b44 0%,#0d212b 42%,#0a111a 100%)}
.box{max-width:340px;margin:18vh auto;text-align:center}.box h1{margin:0 0 4px}.box p{color:var(--muted);margin:0 0 20px}
.box input{width:100%;margin-bottom:12px}.box button{width:100%}#e{color:#ff8a8a;min-height:1.4em;margin-top:10px}
</style></head><body><form class="card box" id="f"><h1>📱 CellOS</h1><p>Digite a senha do painel</p>
<input type="password" id="s" autofocus placeholder="Senha"><button class="pri">Entrar</button><div id="e"></div></form>
<script>
document.getElementById('f').onsubmit=async ev=>{ev.preventDefault();const e=document.getElementById('e');e.textContent='';
const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({senha:document.getElementById('s').value})});
if(r.ok)location.reload();else e.textContent=(await r.json()).erro||'Erro';};
</script></body></html>"""

APP_HTML = r"""<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>CellOS</title>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>""" + STYLE + r"""
.hero{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px;margin-bottom:16px}
.big2{position:relative;overflow:hidden;padding:28px 30px}
.glow{position:absolute;width:190px;height:190px;border-radius:50%;filter:blur(55px);pointer-events:none}
#clock{font-size:62px;font-weight:300;letter-spacing:-1.5px;line-height:1;font-variant-numeric:tabular-nums}
#secs{font-size:20px;color:var(--muted);margin-left:6px;font-variant-numeric:tabular-nums}
.chip{font-size:11px;padding:4px 10px;border-radius:10px;border:1px solid var(--line);background:var(--btn);color:var(--muted)}
.wx{display:flex;align-items:center;gap:22px;position:relative}.wx .ic{font-size:64px;animation:float 4.5s ease-in-out infinite;filter:drop-shadow(0 6px 10px rgba(0,0,0,.3))}
@keyframes float{50%{transform:translateY(-5px)}}.wx .t{font-size:46px;font-weight:600;letter-spacing:-1px}
.badge{font-size:11px;padding:2px 8px;border-radius:9px;font-weight:500;white-space:nowrap}
.b-amber{background:rgba(245,158,11,.15);color:#fcd34d;border:1px solid rgba(245,158,11,.25)}
.b-sky{background:rgba(56,189,248,.12);color:#7dd3fc;border:1px solid rgba(56,189,248,.25);font-family:"JetBrains Mono",monospace}
.b-ok{background:rgba(16,185,129,.12);color:#34d399;border:1px solid rgba(16,185,129,.22)}
.tele{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px;margin-bottom:16px}
.tc{display:flex;flex-direction:column;gap:12px;justify-content:space-between}
.th{display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:13px;color:var(--muted);font-weight:500}
.tv{font-size:36px;font-weight:600;letter-spacing:-.8px;font-variant-numeric:tabular-nums;line-height:1.1}
.tf{display:flex;justify-content:space-between;gap:8px;font-size:12px;color:var(--muted);border-top:1px solid var(--line);padding-top:9px}
.pbar{height:11px;border-radius:99px;background:var(--well);border:1px solid var(--line);padding:2px}
.pbar i{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,#38bdf8,#6366f1 55%,#8b5cf6);
box-shadow:0 0 12px rgba(99,102,241,.4);transition:width .7s cubic-bezier(.22,1,.36,1)}
.pbar i.hot{background:linear-gradient(90deg,#f59e0b,#ef4444);box-shadow:0 0 12px rgba(239,68,68,.4)}
.spark{width:124px;height:50px;flex:none;overflow:visible}
.row2{display:grid;grid-template-columns:minmax(260px,1fr) minmax(300px,2fr);gap:16px;margin-bottom:26px}
@media(max-width:820px){.row2{grid-template-columns:1fr}#clock{font-size:50px}}
.minis{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px}
.mini{border-radius:16px;background:var(--well);border:1px solid var(--line);padding:12px 14px}.mini .v{font-size:18px;font-weight:600;margin-top:4px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fill,minmax(230px,1fr))}
.lbl{font-size:13px;color:var(--muted);margin-bottom:6px}.big{font-size:28px;font-weight:600}
.bar{height:8px;border-radius:6px;background:var(--input);margin-top:10px;overflow:hidden}
.bar i{display:block;height:100%;background:linear-gradient(90deg,#3b82f6,#8b5cf6);border-radius:6px;transition:width .5s}
.sub{font-size:13px;color:var(--muted);margin-top:6px}
.bar i.ind{animation:ind 1.2s ease-in-out infinite alternate}@keyframes ind{from{margin-left:0}to{margin-left:70%}}
.date{color:var(--muted);margin-top:10px;font-size:15px}.date::first-letter{text-transform:uppercase}
.tools{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}.crumbs{flex:1;font-size:14px;min-width:150px}
.crumbs span{cursor:pointer;color:var(--acc)}table{width:100%;border-collapse:collapse}
td,th{padding:9px 8px;text-align:left;border-bottom:1px solid var(--line);font-size:14px}
th{color:var(--muted);font-weight:500}td.n{cursor:pointer;word-break:break-all}td.a{text-align:right;white-space:nowrap}
td.a button{padding:5px 9px;font-size:13px;margin-left:4px}
.gal{display:grid;gap:10px;grid-template-columns:repeat(auto-fill,minmax(140px,1fr))}
.gi{aspect-ratio:1;border-radius:12px;overflow:hidden;background:var(--input);cursor:pointer;position:relative;display:flex;
align-items:center;justify-content:center;flex-direction:column;text-align:center;font-size:12px;padding:6px;word-break:break-all}
.gi img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}.gi .big{font-size:40px}
.gi .play{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:40px;text-shadow:0 2px 8px #000}
.app{display:flex;flex-direction:column;gap:8px}.app .top{display:flex;gap:12px;align-items:center}.app .ic{font-size:34px}
.app h3{margin:0 0 3px;font-size:16px}.alg{width:52px;height:52px;border-radius:15px;background:rgba(255,255,255,.07);display:flex;
align-items:center;justify-content:center;flex:none;font-size:28px}.alg img{width:36px;height:36px;object-fit:contain}.pill{font-size:12px;padding:2px 8px;border-radius:20px;background:var(--btn)}
.pill.ok{background:var(--ok)}.pill.err{background:var(--dan)}.app .btns{display:flex;gap:6px;flex-wrap:wrap;margin-top:auto}
.senha{width:100%;display:flex;gap:8px;align-items:center;font-size:13px;background:var(--input);padding:6px 6px 6px 10px;border-radius:10px}
.senha code{flex:1;font-size:14px;user-select:all}.senha button{padding:4px 10px;font-size:12px}
.uapp{display:flex;gap:14px;align-items:flex-start;cursor:pointer;padding:14px}.uapp:hover{background:var(--btnh)}
.uapp img,.udh img{width:56px;height:56px;border-radius:14px;flex:none;background:var(--input)}
.uapp h3{margin:0 0 4px;font-size:15px}.uapp .sub{margin:0 0 6px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.udh{display:flex;gap:16px;align-items:center}.udh img{width:72px;height:72px}.udh h2{margin:0;background:none;padding:0;backdrop-filter:none}
.ugal{display:flex;gap:10px;overflow-x:auto;padding-bottom:6px}.ugal img{height:220px;border-radius:12px;flex:none}
.udesc{white-space:pre-line;font-size:14px;line-height:1.5}.chk{display:flex;gap:6px;align-items:center;font-size:14px;cursor:pointer}
.note{font-size:12px;color:var(--muted)}.filtros{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px}
.filtros button.on{background:var(--acc);color:#fff}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:none;align-items:center;justify-content:center;padding:20px;z-index:10}
.modal .card{width:min(800px,100%);max-height:85vh;display:flex;flex-direction:column}
#mp{overflow:auto;background:#0c101a;color:#d7dce6;padding:12px;border-radius:10px;font-size:12px;white-space:pre-wrap;flex:1}
#viewer{background:rgba(0,0,0,.92);flex-direction:column;padding:10px}
#viewer .vbar{display:flex;gap:8px;align-items:center;width:100%;color:#fff}#viewer .vbar b{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#vbody{flex:1;display:flex;align-items:center;justify-content:center;width:100%;min-height:0;position:relative}
#vbody img,#vbody video{max-width:100%;max-height:100%;border-radius:8px}#vbody audio{width:min(600px,90%)}
.nav2{position:absolute;top:50%;transform:translateY(-50%);font-size:26px;background:rgba(255,255,255,.12);color:#fff;padding:14px 16px}
.nav2.l{left:6px}.nav2.r{right:6px}
#toast{position:fixed;bottom:22px;right:22px;background:rgba(127,29,29,.85);color:#fff;padding:12px 16px;border-radius:16px;display:none;z-index:20;
border:1px solid rgba(255,255,255,.15);backdrop-filter:blur(22px);box-shadow:0 12px 30px -10px rgba(0,0,0,.6);font-size:14px;max-width:calc(100vw - 44px)}
#toast.ok{background:rgba(19,27,39,.88)}
#termbox{height:calc(100vh - 190px);min-height:300px;background:#0c101a;border-radius:12px;padding:8px;overflow:hidden}
.set{display:flex;flex-direction:column;gap:10px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.sw{width:64px;height:44px;border-radius:10px;cursor:pointer;border:2px solid transparent}.sw.on{border-color:var(--acc)}
.lk{display:flex;gap:8px;align-items:center;padding:6px 0;border-bottom:1px solid var(--line)}.lk span{flex:1;overflow:hidden;text-overflow:ellipsis}
/* ---------- desktop v3.2 ---------- */
body.wopen{overflow:hidden}
#inicio{min-height:100vh;display:flex;flex-direction:column;align-items:center;padding:14px 20px 124px}
.dbar{width:100%;max-width:1240px;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.dbrand{display:flex;align-items:center;gap:9px;font-weight:600;font-size:14px;color:#fff;text-shadow:0 1px 8px rgba(0,0,0,.55)}
.logo{width:30px;height:30px;border-radius:10px;background:linear-gradient(135deg,#38bdf8,#4f46e5);display:flex;align-items:center;
justify-content:center;font-size:16px;box-shadow:0 6px 16px -6px rgba(79,70,229,.6);flex:none}
.dstat{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
.health{font-size:11px;font-weight:500;padding:4px 10px;border-radius:99px;display:inline-flex;gap:6px;align-items:center;
background:rgba(6,40,30,.55);color:#6ee7b7;border:1px solid rgba(16,185,129,.3);backdrop-filter:blur(14px)}
.health.warn{background:rgba(60,35,5,.6);color:#fcd34d;border-color:rgba(245,158,11,.35)}
.health i{width:6px;height:6px;border-radius:50%;background:currentColor;animation:pulse 2s infinite}@keyframes pulse{50%{opacity:.3}}
.ipline{font-size:11px;color:rgba(255,255,255,.85);display:flex;gap:6px;flex-wrap:wrap}
.ipline span{padding:4px 10px;border-radius:99px;background:rgba(15,17,22,.45);border:1px solid rgba(255,255,255,.12);backdrop-filter:blur(14px)}
.dcenter{width:100%;max-width:1160px;margin:auto 0;display:flex;flex-direction:column;align-items:center;gap:28px;padding-top:22px}
.dgreet{margin:0;font-size:clamp(26px,4vw,40px);font-weight:600;letter-spacing:-.8px;text-align:center;color:#fff;text-shadow:0 2px 14px rgba(0,0,0,.45)}
.dsub{margin-top:8px;font-size:14px;color:rgba(255,255,255,.85);text-align:center;text-shadow:0 1px 8px rgba(0,0,0,.65);
display:flex;gap:8px;justify-content:center;flex-wrap:wrap;align-items:center}
.dsub .sep{opacity:.5}.dsub a{cursor:pointer;text-decoration:underline dotted}
.widgets{width:100%;display:grid;grid-template-columns:repeat(3,1fr);gap:20px}
@media(max-width:860px){.widgets{grid-template-columns:1fr}}
.wcol{display:flex;flex-direction:column;align-items:center;gap:8px;min-width:0}
.wl{font-size:12px;font-weight:500;color:rgba(255,255,255,.85);text-shadow:0 1px 6px rgba(0,0,0,.65);letter-spacing:.2px}
.wg{width:100%;height:176px;border-radius:26px;background:rgba(22,24,30,.46);backdrop-filter:blur(26px) saturate(150%);
-webkit-backdrop-filter:blur(26px) saturate(150%);border:1px solid rgba(255,255,255,.14);color:#fff;
box-shadow:0 20px 50px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.16);transition:border-color .2s}
.wg.click{cursor:pointer}.wg.click:hover{border-color:rgba(255,255,255,.3)}
.wfold{padding:14px;display:grid;grid-template-columns:1fr 1fr;gap:12px}
.fbtn{display:flex;align-items:center;gap:10px;text-align:left;padding:10px 12px;border-radius:16px;background:rgba(255,255,255,.06);
border:1px solid rgba(255,255,255,.1);color:#fff;min-width:0}
.fbtn:hover{background:rgba(255,255,255,.15)}
.fic{width:36px;height:32px;border-radius:9px;flex:none;display:flex;align-items:center;justify-content:center;font-size:15px;
background:linear-gradient(145deg,#f97316,#c2410c);box-shadow:0 6px 16px rgba(234,88,12,.4),inset 0 1px 1px rgba(255,255,255,.4);transition:transform .2s}
.fbtn:hover .fic{transform:scale(1.06)}
.fbtn span{font-size:13px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wsto{padding:24px;display:flex;flex-direction:column;justify-content:space-between}
.wsto .k{font-size:12px;color:rgba(255,255,255,.65);font-weight:500}
.wsto .v{font-size:30px;font-weight:600;letter-spacing:-.6px;margin-top:4px}.wsto .v small{font-size:14px;color:rgba(255,255,255,.6);font-weight:500;margin-left:6px;letter-spacing:0}
.wbar{height:8px;border-radius:99px;background:rgba(255,255,255,.15);overflow:hidden;margin-top:10px}
.wbar i{display:block;height:100%;border-radius:99px;background:#fff;box-shadow:0 0 12px rgba(255,255,255,.7);transition:width .7s}
.wbar i.hot{background:#fbbf24;box-shadow:0 0 12px rgba(251,191,36,.7)}
.wlive{padding:16px;display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.lpill{border-radius:999px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);display:flex;flex-direction:column;
align-items:center;justify-content:center;gap:5px;padding:10px 4px;min-width:0;text-align:center}
.lpill .ic{width:30px;height:30px;border-radius:50%;background:rgba(255,255,255,.1);display:flex;align-items:center;justify-content:center;font-size:14px}
.lpill .k{font-size:11px;color:rgba(255,255,255,.6);font-weight:500}.lpill .v{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
.lpill .e{font-size:10px;color:rgba(255,255,255,.45);margin-top:-3px;white-space:nowrap}
.gridwrap{position:relative;width:100%;display:flex;justify-content:center}
.dgrid{width:100%;display:grid;grid-template-columns:repeat(6,1fr);gap:26px 18px;padding:4px 6px 0;min-height:220px;align-content:start}
@media(max-width:900px){.dgrid{grid-template-columns:repeat(4,1fr)}}
@media(max-width:520px){.dgrid{grid-template-columns:repeat(3,1fr);gap:22px 10px}}
.parr{position:absolute;top:62px;width:40px;height:40px;border-radius:50%;padding:0;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.14);
backdrop-filter:blur(18px);color:rgba(255,255,255,.8);font-size:24px;line-height:1;display:flex;align-items:center;justify-content:center}
.parr:hover{background:rgba(255,255,255,.16);color:#fff}.parr.l{left:-58px}.parr.r{right:-58px}@media(max-width:1300px){.parr{display:none}}
.acard{position:relative;display:flex;flex-direction:column;align-items:center;gap:10px;text-decoration:none;cursor:pointer;user-select:none;color:#fff;min-width:0}
.sq{position:relative;width:74px;height:74px;border-radius:22%;display:flex;align-items:center;justify-content:center;font-size:36px;
background:linear-gradient(160deg,#ffffff,#e3e8ef);box-shadow:0 10px 25px rgba(0,0,0,.35),inset 0 1px 1px rgba(255,255,255,.25);
transition:transform .22s cubic-bezier(.34,1.56,.64,1),box-shadow .22s,filter .3s}
.sq img{width:48px;height:48px;object-fit:contain;pointer-events:none}
.acard:hover .sq{transform:translateY(-4px) scale(1.06);box-shadow:0 16px 32px rgba(0,0,0,.5),inset 0 1px 1px rgba(255,255,255,.35)}
.acard:active .sq{transform:scale(.95)}
@media(max-width:520px){.sq{width:62px;height:62px;font-size:30px}.sq img{width:40px;height:40px}}
.acard .nm{font-size:12px;font-weight:500;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-shadow:0 1px 6px rgba(0,0,0,.75)}
.acard.off .sq{filter:grayscale(.85);opacity:.6}
.led{position:absolute;top:-3px;right:-3px;width:13px;height:13px;border-radius:50%;background:#64748b;border:2px solid rgba(15,17,22,.6)}
.led.on{background:#34d399;animation:ping 2s infinite}
@keyframes ping{0%{box-shadow:0 0 0 0 rgba(52,211,153,.55)}70%,100%{box-shadow:0 0 0 7px rgba(52,211,153,0)}}
.acard .rm{position:absolute;top:-8px;left:calc(50% - 46px);display:none;padding:2px 7px;font-size:11px;border-radius:99px;background:rgba(225,29,72,.9);color:#fff;z-index:2}
.acard:hover .rm{display:block}
.acard.add .sq{background:rgba(255,255,255,.08);border:1.5px dashed rgba(255,255,255,.4);color:#fff;font-size:30px;box-shadow:none;backdrop-filter:blur(14px)}
.acard.add .nm{color:rgba(255,255,255,.75)}.acard.drag{opacity:.4}
.dots{display:flex;gap:8px;justify-content:center;min-height:6px;margin-top:-6px}
.dots button{width:6px;height:6px;padding:0;border-radius:99px;background:rgba(255,255,255,.4);transition:width .25s}
.dots button.on{width:20px;background:#fff}
.spill{display:inline-flex;align-items:center;gap:10px;padding:7px 16px;border-radius:99px;font-size:12px;font-weight:500;color:rgba(255,255,255,.9);
background:rgba(22,24,30,.46);backdrop-filter:blur(26px);border:1px solid rgba(255,255,255,.14);box-shadow:0 10px 24px rgba(0,0,0,.3)}
.spill:hover{background:rgba(255,255,255,.15)}.spill kbd{font:11px inherit;color:rgba(255,255,255,.5)}
.orb{width:16px;height:16px;border-radius:50%;background:linear-gradient(45deg,#f59e0b,#ec4899,#6366f1);display:inline-block;flex:none}
/* dock */
.dock{position:fixed;bottom:14px;left:50%;transform:translateX(-50%);z-index:8;display:flex;gap:12px;align-items:flex-end;padding:12px 14px 6px;
border-radius:26px;background:rgba(18,19,24,.68);backdrop-filter:blur(30px) saturate(180%);-webkit-backdrop-filter:blur(30px) saturate(180%);
border:1px solid rgba(255,255,255,.15);box-shadow:0 24px 48px rgba(0,0,0,.6),inset 0 1px 0 rgba(255,255,255,.18);max-width:calc(100vw - 16px);overflow-x:auto;scrollbar-width:none}
.dock::-webkit-scrollbar{display:none}
.dock button{background:none;padding:0;border-radius:0;display:flex;flex-direction:column;align-items:center;gap:4px;flex:none}
.dock button:hover{background:none}.dock button:active{transform:none}
.dic{width:48px;height:48px;border-radius:22%;display:flex;align-items:center;justify-content:center;font-size:24px;color:#fff;
box-shadow:0 8px 18px rgba(0,0,0,.35),inset 0 1px 1px rgba(255,255,255,.3);transition:transform .22s cubic-bezier(.34,1.56,.64,1)}
.dic img{width:32px;height:32px;object-fit:contain}
.dock button:hover .dic{transform:translateY(-6px) scale(1.1)}
.dd{display:block;width:5px;height:4px;border-radius:9px;background:#fff;opacity:0;transition:opacity .2s}.dock button.on .dd{opacity:1}
@media(max-width:600px){.dock{gap:5px;padding:10px 8px 5px;bottom:8px}.dic{width:38px;height:38px;font-size:19px}.dic img{width:25px;height:25px}}
/* janela */
#win{position:fixed;inset:16px 16px 100px;margin:0 auto;max-width:1380px;z-index:6;border-radius:28px;background:rgba(13,14,18,.86);
backdrop-filter:blur(34px) saturate(140%);-webkit-backdrop-filter:blur(34px) saturate(140%);border:1px solid rgba(255,255,255,.1);
box-shadow:0 30px 80px rgba(0,0,0,.6);display:flex;flex-direction:column;overflow:hidden;animation:wopen .3s cubic-bezier(.16,1,.3,1)}
#win[hidden]{display:none}@keyframes wopen{from{opacity:0;transform:scale(.985)}}
body.claro #win{background:rgba(244,246,250,.92)}
.whead{display:flex;align-items:center;gap:10px;padding:18px 22px 12px}
.whead h1{margin:0;font-size:28px;font-weight:700;letter-spacing:-.6px;flex:1}
.wclose{width:36px;height:36px;border-radius:50%;padding:0;display:flex;align-items:center;justify-content:center;font-size:15px}
.wbody{flex:1;overflow:auto;padding:4px 22px 24px}
@media(max-width:600px){#win{inset:0 0 76px;border-radius:0 0 24px 24px}.whead{padding:14px 14px 8px}.wbody{padding:4px 12px 18px}}
#termbox{height:calc(100vh - 250px)}
/* ajustes */
.setwrap{display:grid;grid-template-columns:330px 1fr;gap:20px;align-items:start}@media(max-width:900px){.setwrap{grid-template-columns:1fr}}
.devsum{display:flex;flex-direction:column;align-items:center;gap:14px}
.prev{width:100%;max-width:280px;aspect-ratio:16/10;border-radius:16px;border:2px solid rgba(255,255,255,.18);background-size:cover;background-position:center;
display:flex;flex-direction:column;align-items:center;justify-content:space-between;padding:10px;box-shadow:0 14px 30px rgba(0,0,0,.4)}
.prev b{font-size:9px;color:#fff;text-shadow:0 1px 4px #000}.prev .r{display:grid;gap:5px;width:100%;padding:0 8px}
.prev .r i{display:block;height:20px;border-radius:5px;background:rgba(0,0,0,.4);border:1px solid rgba(255,255,255,.15)}
.prev .r.a i{height:auto;aspect-ratio:1;background:rgba(255,255,255,.9);border:0;display:flex;align-items:center;justify-content:center}
.prev .r.a img{width:70%;height:70%;object-fit:contain}.prev .dk{width:60px;height:7px;border-radius:9px;background:rgba(0,0,0,.6)}
.spec{width:100%;border-radius:16px;background:var(--well);border:1px solid var(--line);font-size:12.5px}
.spec>div:not(.wbar){display:flex;justify-content:space-between;gap:10px;padding:10px 14px;border-bottom:1px solid var(--line)}.spec>div:last-child{border:0}
.senha{flex-wrap:wrap}#applist,#ulist{grid-template-columns:repeat(auto-fill,minmax(270px,1fr))}
.spec span{color:var(--muted)}.spec b{font-weight:500;text-align:right;word-break:break-all}
.spec .wbar{background:var(--line)}.spec .wbar i{background:linear-gradient(90deg,#38bdf8,#6366f1);box-shadow:none}
.sw{background-size:cover!important;background-position:center!important}
/* busca */
#spot{align-items:flex-start;padding-top:12vh;backdrop-filter:blur(8px);z-index:12}
.spotbox{width:min(580px,100%);border-radius:24px;overflow:hidden;background:rgba(22,24,30,.82);backdrop-filter:blur(30px);
border:1px solid rgba(255,255,255,.2);box-shadow:0 30px 70px rgba(0,0,0,.6);color:#fff}
.spotin{display:flex;align-items:center;gap:12px;padding:14px 18px;border-bottom:1px solid rgba(255,255,255,.1)}
.spotin input{flex:1;background:transparent;border:0;box-shadow:none!important;padding:4px 0;font-size:16px;color:#fff;min-width:0}
.spotin kbd{font-size:11px;padding:3px 7px;border-radius:6px;background:rgba(255,255,255,.1);color:rgba(255,255,255,.6)}
#spotres{max-height:min(400px,55vh);overflow:auto;padding:8px}
.sr{width:100%;display:flex;align-items:center;gap:12px;padding:9px 12px;border-radius:14px;background:transparent;text-align:left;color:#fff}
.sr:hover{background:transparent}.sr.on{background:rgba(255,255,255,.11)}
.sr .si{width:32px;height:32px;border-radius:9px;display:flex;align-items:center;justify-content:center;background:rgba(255,255,255,.92);font-size:16px;flex:none}
.sr .si img{width:22px;height:22px;object-fit:contain}
.sr .st{flex:1;font-size:14px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sr .sd{font-size:12px;color:rgba(255,255,255,.5);font-weight:400;margin-left:8px}
.sr .sk{font-size:11px;padding:2px 9px;border-radius:99px;background:rgba(255,255,255,.1);color:rgba(255,255,255,.65);flex:none}
#dlg{z-index:14;backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);background:rgba(0,0,0,.45)}
.dlgbox{width:min(400px,100%)!important;align-items:center;text-align:center;gap:12px;padding:26px 24px 22px;border-radius:26px;
background:rgba(22,24,30,.88);border:1px solid rgba(255,255,255,.16);box-shadow:0 30px 70px rgba(0,0,0,.6);animation:dlgin .22s cubic-bezier(.34,1.56,.64,1)}
body.claro .dlgbox{background:rgba(255,255,255,.95)}
@keyframes dlgin{from{opacity:0;transform:scale(.92)}}
.dlgic{width:54px;height:54px;border-radius:18px;display:flex;align-items:center;justify-content:center;font-size:26px;
background:linear-gradient(160deg,#38bdf8,#4f46e5);box-shadow:0 10px 24px -8px rgba(79,70,229,.7)}
.dlgic.dan{background:linear-gradient(160deg,#fb7185,#e11d48);box-shadow:0 10px 24px -8px rgba(225,29,72,.7)}
.dlgbox b{font-size:17px;word-break:break-word}.dlgbox .sub{margin:0;line-height:1.45}
.dlgbox input{width:100%;text-align:left}
.dlgbt{width:100%;display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:6px}.dlgbt button{padding:11px;border-radius:14px;font-weight:600}
.dlgbt button.dan{background:#e11d48;color:#fff}.dlgbt button.dan:hover{background:#f43f5e}
.msum{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin-bottom:22px}
.msum .card{padding:16px 18px}.msum .v{font-size:26px;font-weight:600;letter-spacing:-.5px;margin-top:4px}
.mhead{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;margin:6px 2px 10px}.mhead b{font-size:15px}
.mlist{display:flex;flex-direction:column;gap:8px;margin-bottom:22px}
.mrow{display:grid;grid-template-columns:44px minmax(120px,1.3fr) minmax(140px,2fr) 70px 150px;gap:14px;align-items:center;
padding:10px 14px;border-radius:18px;background:var(--well);border:1px solid var(--line)}
.mrow .ic{width:44px;height:44px;border-radius:22%;background:linear-gradient(160deg,#fff,#e3e8ef);display:flex;align-items:center;justify-content:center;font-size:22px}
.mrow .ic img{width:30px;height:30px;object-fit:contain}.mrow .nm{font-weight:600;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mrow .mb{display:flex;flex-direction:column;gap:5px}.mrow .mb span{font-size:13px;font-weight:600;font-variant-numeric:tabular-nums}
.mrow .mb i{display:block;height:6px;border-radius:9px;background:var(--line);overflow:hidden}.mrow .mb i b{display:block;height:100%;border-radius:9px;background:linear-gradient(90deg,#38bdf8,#6366f1)}
.mrow .mb i b.hot{background:linear-gradient(90deg,#f59e0b,#ef4444)}
.mrow .cp{font-size:13px;font-variant-numeric:tabular-nums;text-align:right}.mrow .bt{display:flex;gap:6px;justify-content:flex-end}
.mrow .bt button{padding:7px 12px;font-size:13px}.mrow.off{grid-template-columns:44px 1fr auto;opacity:.85}.mrow.off .ic{filter:grayscale(.8);opacity:.7}
@media(max-width:700px){.mrow{grid-template-columns:40px 1fr auto;row-gap:8px}.mrow .ic{width:40px;height:40px}.mrow .mb{grid-column:1/-1;order:5}
.mrow .cp{order:3}.mrow .bt{grid-column:1/-1;order:6}}
#toast{top:18px;bottom:auto;left:50%;right:auto;transform:translateX(-50%);border-radius:99px;font-size:13px;padding:9px 18px;text-align:center}
</style></head><body>
<section id="inicio">
 <div class="dbar"><div class="dbrand"><div class="logo">🪐</div>CellOS</div>
  <div class="dstat"><span class="ipline" id="ipline"></span><span class="health" id="health"><i></i>Carregando…</span></div></div>
 <div class="dcenter">
  <div><h1 class="dgreet" id="greet">Olá.</h1>
   <div class="dsub"><span id="ddata"></span><span class="sep">·</span><span id="dhora" onclick="toggleSeg()" title="Mostrar ou esconder os segundos"
    style="cursor:pointer;font-variant-numeric:tabular-nums"></span><span id="wxcard"></span></div></div>
  <div class="widgets">
   <div class="wcol"><div class="wg wfold" id="wfold"></div><span class="wl">Pastas</span></div>
   <div class="wcol"><div class="wg wsto click" id="wsto" onclick="abrirPasta('aparelho')" title="Abrir os arquivos do aparelho"></div><span class="wl">Armazenamento</span></div>
   <div class="wcol"><div class="wg wlive click" id="wlive" onclick="aba('monitor')" title="Ver quanto cada app usa e parar apps"></div><span class="wl">Uso ao vivo</span></div>
  </div>
  <div class="gridwrap"><button class="parr l" onclick="pagina(-1)" aria-label="Página anterior">‹</button>
   <div class="dgrid" id="tiles"></div><button class="parr r" onclick="pagina(1)" aria-label="Próxima página">›</button></div>
  <div class="dots" id="dots"></div>
  <button class="spill" onclick="spot()"><span class="orb"></span>Buscar<kbd>Ctrl K</kbd></button>
 </div>
</section>
<nav class="dock">
 <button data-t="inicio" class="on" title="Início"><div class="dic" style="background:linear-gradient(160deg,#38bdf8,#4f46e5)">🏠</div><i class="dd"></i></button>
 <button data-t="arquivos" title="Arquivos"><div class="dic" style="background:linear-gradient(180deg,#fcd34d,#f97316 55%,#7e22ce)">📂</div><i class="dd"></i></button>
 <button id="dkfotos" onclick="abrirFotos()" title="Fotos"><div class="dic" style="background:linear-gradient(180deg,#10b981,#115e59)">🖼️</div><i class="dd"></i></button>
 <button data-t="apps" title="Meus apps"><div class="dic" style="background:linear-gradient(180deg,#a78bfa,#6d28d9)">🧩</div><i class="dd"></i></button>
 <button data-t="umbrel" title="Loja"><div class="dic" style="background:linear-gradient(180deg,#38bdf8,#1d4ed8)">🛍️</div><i class="dd"></i></button>
 <button id="dkjelly" onclick="abrirApp('jellyfin')" title="Jellyfin" style="display:none"><div class="dic" style="background:#11131a"><img id="dkjimg" alt=""></div><i class="dd"></i></button>
 <button data-t="terminal" title="Terminal"><div class="dic" style="background:linear-gradient(180deg,#065f46,#09090b);border:1px solid rgba(16,185,129,.35)">⌨️</div><i class="dd"></i></button>
 <button data-t="ajustes" title="Ajustes"><div class="dic" style="background:linear-gradient(180deg,#64748b,#1e293b)">⚙️</div><i class="dd"></i></button>
</nav>
<main id="win" hidden><div class="whead"><h1 id="wtitle"></h1><button class="wclose" onclick="aba('inicio')" title="Fechar (Esc)">✕</button></div><div class="wbody">
<section id="arquivos" hidden><div class="card">
 <div class="tools"><div class="crumbs" id="crumbs"></div>
 <button id="vmode" onclick="trocarModo()">🖼️ Galeria</button>
 <button onclick="novaPasta()">Nova pasta</button><button class="pri" onclick="document.getElementById('up').click()">Enviar</button>
 <input type="file" id="up" multiple hidden></div><div id="upst" class="sub"></div><div id="flist"></div>
</div></section>
<section id="apps" hidden><div class="tools"><div class="filtros" id="filtros" style="flex:1;margin:0"></div>
 <button class="pri" onclick="abrirPhp()">🐘 ＋ Site PHP</button>
 <button onclick="$('novoapp').style.display='flex'">＋ App personalizado</button></div><div class="grid" id="applist"></div></section>
<section id="umbrel" hidden>
 <div class="tools"><input id="ubusca" placeholder="Buscar na loja do Umbrel…" style="flex:1;min-width:180px" oninput="desenharUmbrel()">
  <label class="chk"><input type="checkbox" id="usos22" onchange="desenharUmbrel()"> Só os que rodam no S22</label>
  <button onclick="atualizarUmbrel()">Atualizar catálogo</button></div>
 <div class="filtros" id="ucats"></div><div class="sub" id="uinfo" style="margin-bottom:12px"></div>
 <div class="grid" id="ulist"></div></section>
<section id="monitor" hidden>
 <div class="msum" id="msum"></div>
 <div class="mhead"><b>Rodando agora</b><span class="note">Somando todos os processos de cada app · atualiza a cada 2 s</span></div>
 <div class="mlist" id="mlist"></div>
 <div class="mhead" id="mph"><b>Parados</b></div><div class="mlist" id="mpar"></div>
</section>
<section id="terminal" hidden><div class="tools"><div class="sub" style="flex:1">Terminal do Ubuntu no celular. Continua aberto mesmo se você trocar de aba.</div>
 <button onclick="novoTerminal()">Nova sessão</button></div><div id="termbox"></div></section>
<section id="ajustes" hidden><div class="setwrap"><aside class="card devsum" id="devsum"></aside><div><div class="grid" style="grid-template-columns:repeat(auto-fill,minmax(300px,1fr))">
 <div class="card set"><b>Seu nome</b><div class="sub" style="margin:0">Aparece na saudação do Início.</div>
  <div class="row"><input id="unome" placeholder="Ex.: Maria" style="flex:1"><button class="pri" onclick="salvarUI({nome:$('unome').value.trim()});relogio()">Salvar</button></div></div>
 <div class="card set"><b>Tema</b><div class="row"><button id="t-escuro" onclick="salvarUI({tema:'escuro'})">🌙 Escuro</button>
  <button id="t-claro" onclick="salvarUI({tema:'claro'})">☀️ Claro</button></div></div>
 <div class="card set"><b>Papel de parede</b><div class="row" id="swatches"></div>
  <div class="row"><button onclick="document.getElementById('wp').click()">Enviar imagem…</button><input type="file" id="wp" accept="image/*" hidden></div></div>
 <div class="card set"><b>Clima</b><div class="sub" id="cidadeAtual"></div>
  <div class="row"><input id="cbusca" placeholder="Nome da cidade" style="flex:1"><button onclick="buscarCidade()">Buscar</button></div>
  <div id="cres" class="set"></div></div>
 <div class="card set"><b>Atalhos personalizados</b><div class="sub">Aparecem no Início, junto dos apps. Ex.: o roteador.</div>
  <div class="row"><input id="lkic" placeholder="🔗" style="width:58px"><input id="lknome" placeholder="Nome" style="flex:1"></div>
  <div class="row"><input id="lkurl" placeholder="http://192.168.0.1" style="flex:1"><button class="pri" onclick="addLink($('lknome').value,$('lkurl').value,$('lkic').value)">Adicionar</button></div>
  <div id="lklist"></div></div>
</div><p class="note" id="versao"></p></div></div></section>
</div></main>
<div class="modal" id="modal"><div class="card"><div class="tools"><b id="mt" style="flex:1"></b>
 <button onclick="logAtual&&verLog(logAtual)">Atualizar</button><button onclick="fecharLog()">Fechar</button></div><pre id="mp"></pre></div></div>
<div class="modal" id="viewer"><div class="vbar"><b id="vname"></b><button onclick="baixar(midias[vi].p)">Baixar</button><button onclick="fecharViewer()">✕</button></div>
 <div id="vbody"></div></div>
<div class="modal" id="novasenha"><div class="card set" style="width:min(420px,100%)">
 <div class="tools" style="margin:0"><b style="flex:1" id="snt">Senha</b><button onclick="$('novasenha').style.display='none'">✕</button></div>
 <div class="sub" style="margin:0">Escolha a senha de acesso (mínimo <span id="snmin">8</span> caracteres, sem espaços, aspas, \ , ` ou $).
  Se o app estiver rodando, ele reinicia sozinho.</div>
 <input id="sn1" type="password" placeholder="Nova senha" autocomplete="new-password">
 <input id="sn2" type="password" placeholder="Repita a senha" autocomplete="new-password" onkeydown="if(event.key==='Enter')salvarSenha()">
 <div class="row"><button class="pri" id="snok" onclick="salvarSenha()">Salvar senha</button>
  <button id="sngerar" onclick="salvarSenha(1)">Pular (gerar automática)</button></div></div></div>
<div class="modal" id="redef"><div class="card set" style="width:min(430px,100%)">
 <div class="tools" style="margin:0"><b style="flex:1" id="rdt">Redefinir senha</b><button onclick="$('redef').style.display='none'">✕</button></div>
 <div class="sub" style="margin:0">Troca a senha de um usuário direto no app. Para confirmar que é você, digite a senha do <b>painel</b>.</div>
 <label class="sub" style="margin:0">Usuário</label><select id="rdu"></select>
 <input id="rd1" type="password" placeholder="Senha nova" autocomplete="new-password">
 <input id="rd2" type="password" placeholder="Repita a senha nova" autocomplete="new-password">
 <input id="rdp" type="password" placeholder="Senha do painel (a que você usa para entrar aqui)" autocomplete="current-password" onkeydown="if(event.key==='Enter')redefinir()">
 <div class="note" id="rdn"></div>
 <div class="row"><button class="pri" id="rdok" onclick="redefinir()">Redefinir senha</button></div></div></div>
<div class="modal" id="novophp"><div class="card set" style="width:min(480px,100%)">
 <div class="tools" style="margin:0"><b style="flex:1">🐘 Novo site PHP</b><button onclick="$('novophp').style.display='none'">✕</button></div>
 <div class="sub" style="margin:0">Serve uma pasta com PHP 8.5. Se a pasta não existir, o painel cria com uma página de teste.
  Projetos <b>Laravel</b> são detectados sozinhos (usa o <code>artisan serve</code>).</div>
 <div class="row"><input id="phic" placeholder="🐘" style="width:58px"><input id="phnome" placeholder="Nome do site" style="flex:1" oninput="sugerirPasta()">
  <input id="phporta" placeholder="Porta" type="number" style="width:100px"></div>
 <label class="sub" style="margin:0">Pasta (home = sua pasta no Ubuntu, celular = armazenamento do S22)</label>
 <input id="phpasta" placeholder="home/sites/meu-app">
 <div class="note">Para enviar seus arquivos, use a aba <b>Arquivos</b> ou o VS Code. Banco: MariaDB em 127.0.0.1, usuário <b>painel</b>.</div>
 <div class="row"><button class="pri" onclick="criarPhp()">Criar e iniciar</button></div></div></div>
<div class="modal" id="novoapp"><div class="card set" style="overflow:auto">
 <div class="tools"><b style="flex:1">＋ App personalizado</b><button onclick="$('novoapp').style.display='none'">✕</button></div>
 <div class="sub" style="margin:0">Para apps do selfh.st que tenham um programa para <b>Linux ARM64</b> (aarch64) sem Docker.
 Os comandos rodam no Ubuntu do UserLAnd. Use <code>$DIR</code> para a pasta do app.</div>
 <div class="row"><input id="caic" placeholder="📦" style="width:58px"><input id="canome" placeholder="Nome do app" style="flex:1">
  <input id="caporta" placeholder="Porta" type="number" style="width:100px"></div>
 <input id="cadesc" placeholder="Descrição (opcional)">
 <label class="sub" style="margin:0">Comando de instalação (roda uma vez)</label>
 <textarea id="cainst" rows="3" placeholder='curl -fL -o "$DIR/app" https://exemplo.com/app-linux-arm64 && chmod +x "$DIR/app"'></textarea>
 <label class="sub" style="margin:0">Comando para iniciar (precisa ficar rodando, sem ir para o fundo)</label>
 <textarea id="castart" rows="2" placeholder='exec "$DIR/app" --port 9000'></textarea>
 <div class="row"><button class="pri" onclick="criarApp()">Adicionar à loja</button></div></div></div>
<div class="modal" id="novolink"><div class="card set" style="width:min(440px,100%)">
 <div class="tools" style="margin:0"><b style="flex:1">＋ Adicionar atalho</b><button onclick="$('novolink').style.display='none'">✕</button></div>
 <div class="sub" style="margin:0">Atalho para qualquer endereço: roteador, impressora, outro servidor… Para instalar um app no S22,
  use a aba <a href="#" onclick="$('novolink').style.display='none';aba('apps');return false">Apps</a>.</div>
 <div class="row"><input id="nlic" placeholder="🔗" style="width:58px"><input id="nlnome" placeholder="Nome" style="flex:1"></div>
 <input id="nlurl" placeholder="http://192.168.0.1">
 <div class="row"><button class="pri" onclick="addLink($('nlnome').value,$('nlurl').value,$('nlic').value)&&($('novolink').style.display='none')">Salvar atalho</button></div></div></div>
<div class="modal" id="udet"><div class="card set" style="width:min(860px,100%);overflow:auto" id="udbody"></div></div>
<div id="toast"></div>
<div class="modal" id="dlg"><div class="card set dlgbox" role="dialog" aria-modal="true" aria-labelledby="dlgt"><div class="dlgic" id="dlgic"></div>
 <b id="dlgt"></b><div class="sub" id="dlgx"></div><input id="dlgin" autocomplete="off">
 <div class="dlgbt"><button id="dlgno">Cancelar</button><button id="dlgok" class="pri">OK</button></div></div></div>
<div class="modal" id="spot" onclick="if(event.target===this)fecharSpot()"><div class="spotbox"><div class="spotin"><span class="orb"></span><input id="busca" placeholder="Buscar apps, pastas e ajustes…" autocomplete="off" oninput="spotR()"><kbd>Esc</kbd></div><div id="spotres"></div></div></div>
<script>
const $=id=>document.getElementById(id);const q=encodeURIComponent;
let cwd='',logAtual=null,ultimo=null,UI={},modo=localStorage.modo||'lista',itens=[],midias=[],vi=0,filtro='Todos';
const PRESETS=['radial-gradient(circle at 15% 15%,#133b44 0%,#0d212b 42%,#0a111a 100%)',
'radial-gradient(circle at 20% 10%,#172554 0%,#0f172a 48%,#070b14 100%)','radial-gradient(circle at 80% 15%,#134e4a 0%,#1e1b4b 45%,#090d16 100%)',
'radial-gradient(circle at 50% 0%,#1e293b 0%,#0f172a 50%,#05070c 100%)','linear-gradient(135deg,#3a1c71,#d76d77,#ffaf7b)',
'linear-gradient(135deg,#134e5e,#71b280)','linear-gradient(135deg,#e0eafc,#cfdef3)','linear-gradient(135deg,#ff9a9e,#fad0c4)',
'radial-gradient(circle at 50% 15%,rgba(255,165,90,.12),transparent 55%),linear-gradient(rgba(10,14,24,.2),rgba(8,10,16,.6)),url(https://images.unsplash.com/photo-1506744038136-46273834b3fb?auto=format&fit=crop&w=2400&q=80)',
'radial-gradient(circle at 50% 15%,rgba(255,165,90,.12),transparent 55%),linear-gradient(rgba(10,14,24,.2),rgba(8,10,16,.6)),url(https://images.unsplash.com/photo-1448375240586-882707db888b?auto=format&fit=crop&w=2400&q=80)',
'radial-gradient(circle at 50% 15%,rgba(255,165,90,.12),transparent 55%),linear-gradient(rgba(10,14,24,.2),rgba(8,10,16,.6)),url(https://images.unsplash.com/photo-1464822759023-fed622ff2c3b?auto=format&fit=crop&w=2400&q=80)',
'radial-gradient(circle at 50% 15%,rgba(255,165,90,.12),transparent 55%),linear-gradient(rgba(10,14,24,.2),rgba(8,10,16,.6)),url(https://images.unsplash.com/photo-1531366936337-7c912a4589a7?auto=format&fit=crop&w=2400&q=80)'];
const PRESET_NOMES=['Teal','Azul profundo','Aurora','Obsidiana','Pôr do sol','Floresta','Nuvem','Rosa','Lago ao entardecer','Floresta na névoa','Picos nevados','Aurora boreal'];
const FUNDO0='preset:8';
const LOGOS='https://cdn.jsdelivr.net/gh/selfhst/icons/';
let segOn=localStorage.seg!=='0',hcat='Todos',busca='';
const IMG=/\.(jpe?g|png|gif|webp|bmp|svg|avif|heic)$/i,VID=/\.(mp4|webm|mkv|mov|m4v|3gp)$/i,AUD=/\.(mp3|m4a|aac|ogg|opus|flac|wav)$/i;
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function toast(m,ok){const t=$('toast');t.textContent=(ok?'✨ ':'⚠️ ')+m;t.className=ok?'ok':'';t.style.display='block';
 clearTimeout(t._h);t._h=setTimeout(()=>t.style.display='none',3500)}
async function api(url,opts){const r=await fetch(url,opts);if(r.status===401){location.reload();throw new Error('login')}
 let j;try{j=await r.json()}catch(e){j={}}if(!r.ok)throw new Error(j.erro||('Erro '+r.status));return j}
const post=(url,data)=>api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
function fmt(b){if(b==null)return'—';const u=['B','KB','MB','GB','TB'];let i=0;while(b>=1024&&i<4){b/=1024;i++}return b.toFixed(i?1:0)+' '+u[i]}
function dur(s){if(s==null)return'—';const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return(d?d+'d ':'')+h+'h '+m+'min'}
function pct(u,t){return t?Math.round(100*u/t):0}
function card(lbl,big,sub,p){return `<div class="card"><div class="lbl">${lbl}</div><div class="big">${big}</div>`+
 (p!=null?`<div class="bar"><i style="width:${p}%"></i></div>`:'')+(sub?`<div class="sub">${sub}</div>`:'')+'</div>'}
const appUrl=a=>`${a.https?'https:':location.protocol}//${location.hostname}:${a.port}`;

/* ---------- abas ---------- */
const TIT={arquivos:'Arquivos',apps:'Meus apps',umbrel:'Loja',monitor:'Monitor',terminal:'Terminal',ajustes:'Ajustes'};
function aba(t){document.querySelectorAll('nav button[data-t]').forEach(x=>x.classList.toggle('on',x.dataset.t===t));
 Object.keys(TIT).forEach(s=>$(s).hidden=s!==t);$('win').hidden=t==='inicio';document.body.classList.toggle('wopen',t!=='inicio');
 if(TIT[t]){$('wtitle').textContent=TIT[t];$('win').style.animation='none';$('win').offsetHeight;$('win').style.animation=''}
 if(t==='arquivos')abrir(cwd);if(t==='umbrel')carregarUmbrel();if(t==='terminal')iniciarTerminal();if(t==='ajustes')desenharAjustes();if(t==='monitor')monitorar();
 if(t==='terminal'&&fit)setTimeout(()=>fit.fit(),50)}
document.querySelectorAll('nav button[data-t]').forEach(b=>b.onclick=()=>aba(b.dataset.t));

/* ---------- relógio e clima ---------- */
function relogio(){const d=new Date(),h=d.getHours();
 $('greet').textContent=(h>=5&&h<12?'Bom dia':h>=12&&h<18?'Boa tarde':'Boa noite')+(UI.nome?', '+UI.nome:'')+'.';
 $('dhora').textContent=d.toLocaleTimeString('pt-BR',{hour:'2-digit',minute:'2-digit'})+(segOn?':'+String(d.getSeconds()).padStart(2,'0'):'');
 const dt=d.toLocaleDateString('pt-BR',{weekday:'long',day:'numeric',month:'long'});$('ddata').textContent=dt[0].toUpperCase()+dt.slice(1)}
function toggleSeg(){segOn=!segOn;localStorage.seg=segOn?'1':'0';relogio();toast(segOn?'Segundos ativados':'Relógio minimalista',1)}
setInterval(relogio,1000);relogio();
const WX={0:['☀️','Céu limpo'],1:['🌤️','Poucas nuvens'],2:['⛅','Parcialmente nublado'],3:['☁️','Nublado'],45:['🌫️','Neblina'],48:['🌫️','Neblina'],
51:['🌦️','Garoa fraca'],53:['🌦️','Garoa'],55:['🌦️','Garoa forte'],61:['🌧️','Chuva fraca'],63:['🌧️','Chuva'],65:['🌧️','Chuva forte'],
71:['🌨️','Neve fraca'],73:['🌨️','Neve'],75:['❄️','Neve forte'],80:['🌦️','Pancadas fracas'],81:['🌧️','Pancadas de chuva'],82:['⛈️','Pancadas fortes'],
95:['⛈️','Trovoadas'],96:['⛈️','Trovoadas com granizo'],99:['⛈️','Trovoadas com granizo']};
async function clima(){const c=UI.cidade,el=$('wxcard');
 if(!c){el.innerHTML='<span class="sep">·</span> <a onclick="aba(\'ajustes\')">🌤️ Escolher cidade do clima</a>';return}
 try{const r=await fetch(`https://api.open-meteo.com/v1/forecast?latitude=${c.lat}&longitude=${c.lon}&current=temperature_2m,apparent_temperature,weather_code,relative_humidity_2m,wind_speed_10m,is_day&daily=temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days=1`);
  const d=await r.json(),cur=d.current;let w=WX[cur.weather_code]||['🌡️',''];if(!cur.is_day&&cur.weather_code<=1)w=['🌙',w[1]];
  el.innerHTML=`<span class="sep">·</span> <span title="${esc(w[1])} · Sensação ${Math.round(cur.apparent_temperature)}° · Máx ${Math.round(d.daily.temperature_2m_max[0])}° · Mín ${Math.round(d.daily.temperature_2m_min[0])}° · Umidade ${cur.relative_humidity_2m}% · Vento ${Math.round(cur.wind_speed_10m)} km/h">${w[0]} ${Math.round(cur.temperature_2m)}°C em ${esc(c.nome)}</span>`}
 catch(e){el.innerHTML=''}}
setInterval(clima,15*60*1000);

/* ---------- visual ---------- */
async function carregarUI(){UI=await api('/api/ui');aplicarUI();clima();relogio();if(ultimo){assinatura='';desenhar(ultimo)}}
function aplicarUI(){document.body.classList.toggle('claro',UI.tema==='claro');const f=UI.fundo||FUNDO0;
 document.body.style.backgroundImage=f==='imagem'?`url(/api/wallpaper?v=${UI.wpv||0})`:PRESETS[+f.split(':')[1]||0]}
async function salvarUI(m){Object.assign(UI,m);aplicarUI();desenharAjustes();try{await post('/api/ui',m)}catch(e){toast(e.message)}}
function desenharAjustes(){$('t-escuro').className=UI.tema!=='claro'?'pri':'';$('t-claro').className=UI.tema==='claro'?'pri':'';
 $('swatches').innerHTML=PRESETS.map((p,i)=>`<div class="sw ${(UI.fundo||FUNDO0)==='preset:'+i?'on':''}" title="${esc(PRESET_NOMES[i])}" style="background:${p.replace('w=2400','w=240')}" onclick="salvarUI({fundo:'preset:${i}'})"></div>`).join('');
 desenharDev();
 if(document.activeElement!==$('unome'))$('unome').value=UI.nome||'';
 $('cidadeAtual').textContent=UI.cidade?'Cidade atual: '+UI.cidade.nome:'Nenhuma cidade escolhida.';
 $('lklist').innerHTML=(UI.links||[]).map(l=>`<div class="lk">${esc(l.icone)} <span>${esc(l.nome)} — ${esc(l.url)}</span><button class="dan" data-id="${esc(l.id)}" onclick="delLink(this.dataset.id)">Remover</button></div>`).join('');
 if(ultimo)$('versao').textContent='CellOS versão '+ultimo.sistema.versao}
$('wp').onchange=async ev=>{const f=ev.target.files[0];if(!f)return;try{await api('/api/wallpaper',{method:'POST',body:f});
 await salvarUI({fundo:'imagem'});UI.wpv=Date.now();aplicarUI()}catch(e){toast(e.message)}ev.target.value=''};
async function buscarCidade(){const n=$('cbusca').value.trim();if(!n)return;
 try{const r=await fetch('https://geocoding-api.open-meteo.com/v1/search?count=5&language=pt&name='+q(n));const d=await r.json();
  const rs=d.results||[];$('cres').innerHTML=rs.length?'':'<div class="sub">Nenhuma cidade encontrada.</div>';
  rs.forEach(c=>{const b=document.createElement('button');const nome=[c.name,c.admin1,c.country].filter(Boolean).join(', ');b.textContent=nome;
   b.onclick=async()=>{await salvarUI({cidade:{nome:c.name,lat:c.latitude,lon:c.longitude}});$('cres').innerHTML='';clima()};$('cres').appendChild(b)})}
 catch(e){toast('Não consegui buscar a cidade')}}
function addLink(nome,url,icone){nome=(nome||'').trim();url=(url||'').trim();icone=(icone||'').trim()||'🔗';
 if(!nome||!url){toast('Preencha nome e endereço');return false}if(!/^https?:\/\//i.test(url))url='http://'+url;
 const links=[...(UI.links||[]),{id:Math.random().toString(36).slice(2,10),nome,url,icone}];
 ['lknome','lkurl','lkic','nlnome','nlurl','nlic'].forEach(x=>$(x).value='');salvarUI({links});if(ultimo)desenhar(ultimo);
 toast(nome+' adicionado ao Início',1);return true}
function proxFundo(){const i=(((+(String(UI.fundo||FUNDO0).split(':')[1]))||0)+1)%PRESETS.length;
 salvarUI({fundo:'preset:'+i});toast('Papel de parede: '+PRESET_NOMES[i],1)}
function spot(){$('spot').style.display='flex';$('busca').value='';spotR();setTimeout(()=>$('busca').focus(),30)}
function fecharSpot(){$('spot').style.display='none'}
function norm(s){return String(s||'').toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g,'')}
let SR=[],sri=0;
function spotItens(){const L=[],d=ultimo;
 if(d){d.apps.filter(a=>a.installed).forEach(a=>L.push({t:a.name,d:a.running?(a.web?'porta '+a.port:'rodando'):'parado',k:'App',ic:a.icon,logo:a.logo,
   run:()=>a.web?abrirApp(a.id):aba('apps')}));
  (UI.links||[]).forEach(l=>L.push({t:l.nome,d:l.url,k:'Atalho',ic:l.icone,run:()=>window.open(l.url,'_blank','noopener')}))}
 PASTAS.forEach(p=>L.push({t:p.n,d:p.p,k:'Pasta',ic:p.i,run:()=>abrirPasta(p.p)}));
 [['Arquivos','📂','arquivos'],['Monitor: memória e CPU de cada app','📊','monitor'],['Meus apps','🧩','apps'],['Loja de apps','🛍️','umbrel'],['Terminal','⌨️','terminal'],['Ajustes','⚙️','ajustes'],
  ['Papel de parede e tema','🎨','ajustes'],['Clima e cidade','🌤️','ajustes'],['Seu nome','👤','ajustes'],['Atalhos personalizados','🔗','ajustes']]
  .forEach(([t,i,s])=>L.push({t,k:'Sistema',ic:i,run:()=>aba(s)}));
 L.push({t:'Próximo papel de parede',k:'Ação',ic:'🎨',run:proxFundo},{t:'Novo site PHP',k:'Ação',ic:'🐘',run:()=>{aba('apps');abrirPhp()}},
  {t:'Adicionar atalho',k:'Ação',ic:'＋',run:()=>$('novolink').style.display='flex'},
  ...(d?d.apps.filter(a=>a.contas&&a.installed).map(a=>({t:'Esqueci a senha do '+a.name,k:'Ação',ic:'🔑',run:()=>abrirRedef(a.id)})):[]),{t:'Sair do painel',k:'Ação',ic:'🚪',run:sair});
 if(d)d.apps.filter(a=>!a.installed).forEach(a=>L.push({t:a.name,d:a.cat,k:'Instalar',ic:a.icon,logo:a.logo,run:()=>{filtro=a.cat;aba('apps');desenhar(ultimo)}}));
 return L}
function spotR(){const t=norm($('busca').value.trim());
 SR=spotItens().filter(x=>t?norm(x.t+' '+(x.d||'')+' '+x.k).includes(t):x.k!=='Instalar').slice(0,t?12:9);sri=0;
 $('spotres').innerHTML=SR.length?SR.map((x,i)=>{const ic=x.logo?`<img src="${LOGOS}${x.logo}" alt="" data-e="${esc(x.ic)}" onerror="this.replaceWith(this.dataset.e)">`:esc(x.ic||'•');
  return `<button class="sr${i?'':' on'}" onmouseenter="marcarSR(${i})" onclick="rodarSR(${i})"><span class="si">${ic}</span>
  <span class="st">${esc(x.t)}${x.d?`<span class="sd">${esc(x.d)}</span>`:''}</span><span class="sk">${esc(x.k)}</span></button>`}).join('')
  :'<div class="sub" style="padding:12px;color:rgba(255,255,255,.6)">Nada encontrado.</div>'}
function marcarSR(i){sri=i;document.querySelectorAll('#spotres .sr').forEach((b,j)=>b.classList.toggle('on',j===i))}
function rodarSR(i){const x=SR[i];if(!x)return;fecharSpot();x.run()}
$('busca').addEventListener('keydown',e=>{if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();if(!SR.length)return;
  marcarSR((sri+(e.key==='ArrowDown'?1:SR.length-1))%SR.length);document.querySelectorAll('#spotres .sr')[sri].scrollIntoView({block:'nearest'})}
 else if(e.key==='Enter'){e.preventDefault();rodarSR(sri)}});
document.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();spot();return}
 if(e.key!=='Escape')return;if($('dlg').style.display==='flex'){dlgFim(null);return}const abertos=[...document.querySelectorAll('.modal')].filter(m=>m.id!=='viewer'&&m.style.display==='flex');
 if(abertos.length){abertos.forEach(m=>m.style.display='none');return}
 if($('viewer').style.display==='flex'||e.target.closest&&e.target.closest('#termbox'))return;if(!$('win').hidden)aba('inicio')});
function delLink(id){salvarUI({links:(UI.links||[]).filter(l=>l.id!==id)});if(ultimo)desenhar(ultimo)}

/* ---------- início e apps ---------- */
async function atualizar(){try{const d=await api('/api/status');ultimo=d;desenhar(d)}catch(e){}}
let assinatura='';
const PASTAS=[{n:'Downloads',p:'aparelho/Download',i:'⬇️'},{n:'Documentos',p:'aparelho/Documents',i:'📄'},{n:'Fotos',p:'aparelho/DCIM',i:'🖼️'},
 {n:'Vídeos',p:'aparelho/Movies',i:'🎬'},{n:'Músicas',p:'aparelho/Music',i:'🎵'},{n:'Imagens',p:'aparelho/Pictures',i:'🏞️'},{n:'Pasta do Ubuntu',p:'home',i:'🐧'}];
$('wfold').innerHTML=PASTAS.slice(0,4).map(p=>`<button class="fbtn" data-p="${esc(p.p)}" onclick="abrirPasta(this.dataset.p)" title="${esc(p.p)}"><div class="fic">${p.i}</div><span>${esc(p.n)}</span></button>`).join('');
function abrirPasta(p){cwd=p;aba('arquivos')}
function abrirApp(id){const a=ultimo&&ultimo.apps.find(x=>x.id===id);if(!a)return;
 if(!a.running){acao(id,'iniciar');toast('Iniciando '+a.name+'… clique de novo em alguns segundos.',1);return}
 window.open(appUrl(a),'_blank','noopener')}
function abrirFotos(){const nc=ultimo&&ultimo.apps.find(a=>a.id==='nextcloud'&&a.installed);
 if(nc){if(!nc.running){acao('nextcloud','iniciar');toast('Iniciando o Nextcloud… clique de novo em alguns segundos.',1);return}
  window.open(appUrl(nc)+'/index.php/apps/memories/','_blank','noopener');return}
 modo='galeria';localStorage.modo=modo;abrirPasta('aparelho/DCIM')}
function lp(ic,k,v,e){return `<div class="lpill"><div class="ic">${ic}</div><div class="k">${k}</div><div class="v">${v}</div><div class="e">${e||'&nbsp;'}</div></div>`}
let pag=0,tileIds=[],devH='';const POR=12;
function desenharInicio(d){const s=d.sistema,ips=s.ips||{},inst=d.apps.filter(a=>a.installed);
 $('ipline').innerHTML=(ips.lan?`<span title="IP na rede Wi-Fi">📶 ${esc(ips.lan)}</span>`:'')+
  (ips.tailscale?`<span title="Acesso remoto pelo Tailscale">🛡️ ${esc(ips.tailscale)}</span>`:'<span>Tailscale desligado</span>');
 const rp=s.mem?pct(s.mem.used,s.mem.total):0,dk=s.disks[0],dp=dk?pct(dk.used,dk.total):0,probs=[];
 if(s.cpu>85)probs.push('CPU alta');if(rp>92)probs.push('memória cheia');if(dp>92)probs.push('disco quase cheio');
 if(s.temp_cpu>75)probs.push('celular quente');if(d.apps.some(a=>a.failed))probs.push('app com falha');
 const hl=$('health');hl.className='health'+(probs.length?' warn':'');hl.innerHTML='<i></i>'+(probs.length?'Atenção: '+probs.join(', '):'Sistema saudável');
 $('wsto').innerHTML=dk?`<div><div class="k">Armazenamento do celular</div><div class="v">${fmt(dk.used)}<small>/ ${fmt(dk.total)}</small></div></div>
  <div><div class="k" style="color:rgba(255,255,255,.8)">${fmt(dk.total-dk.used)} livres · ${dp}% usado</div><div class="wbar"><i class="${dp>90?'hot':''}" style="width:${dp}%"></i></div></div>`
  :'<div class="k">Sem dados do disco</div>';
 $('wlive').innerHTML=lp('🧠','CPU',s.cpu!=null?Math.round(s.cpu)+'%':'—',s.cpu_est?'estimado':(s.ghz?s.ghz.toFixed(1)+' GHz':''))+
  lp('💾','Memória',s.mem?fmt(s.mem.used):'—',s.mem?rp+'% de '+fmt(s.mem.total):'')+
  lp('🌡️','Temperatura',s.temp_cpu!=null?Math.round(s.temp_cpu)+'°C':'—',s.temp_cpu!=null?(s.temp_cpu>70?'quente':'normal'):'');
 const jf=inst.find(a=>a.id==='jellyfin');$('dkjelly').style.display=jf?'':'none';
 if(jf&&jf.logo&&!$('dkjimg').src)$('dkjimg').src=LOGOS+jf.logo;
 $('dkfotos').title=inst.some(a=>a.id==='nextcloud')?'Fotos (Memories, no Nextcloud)':'Fotos (galeria do celular)';
 if(!$('ajustes').hidden)desenharDev();
 const tiles=[];inst.filter(a=>a.web).forEach(a=>tiles.push({id:'app:'+a.id,app:a.id,nome:a.name,icone:a.icon,logo:a.logo,url:appUrl(a),port:a.port,on:a.running}));
 (UI.links||[]).forEach(l=>{let pt='';try{pt=new URL(l.url).port}catch(e){}tiles.push({id:'link:'+l.id,link:l.id,nome:l.nome,icone:l.icone,url:l.url,port:pt})});
 const ordem=UI.ordem||[];tiles.sort((a,b)=>{const x=ordem.indexOf(a.id),y=ordem.indexOf(b.id);return(x<0?999:x)-(y<0?999:y)});
 tileIds=tiles.map(x=>x.id);const np=Math.max(1,Math.ceil((tiles.length+1)/POR));if(pag>=np)pag=np-1;
 const vis=[...tiles,{add:1}].slice(pag*POR,pag*POR+POR);
 const sig=JSON.stringify([vis,pag,np]);if(sig===assinatura)return;assinatura=sig;
 $('dots').innerHTML=np>1?Array.from({length:np},(_,i)=>`<button class="${i===pag?'on':''}" onclick="irPag(${i})" aria-label="Página ${i+1}"></button>`).join(''):'';
 document.querySelectorAll('.parr').forEach(b=>b.style.visibility=np>1?'':'hidden');
 $('tiles').innerHTML=vis.map(x=>{if(x.add)return `<div class="acard add" onclick="$('novolink').style.display='flex'" title="Adicionar um atalho"><div class="sq">＋</div><div class="nm">Adicionar</div></div>`;
  const ic=x.logo?`<img src="${LOGOS}${x.logo}" alt="" data-e="${esc(x.icone)}" onerror="this.replaceWith(this.dataset.e)">`:esc(x.icone);
  return `<a class="acard${x.app&&!x.on?' off':''}" draggable="true" data-id="${esc(x.id)}" data-app="${esc(x.app||'')}" data-on="${x.on?1:0}"
  target="_blank" rel="noopener" href="${esc(x.url)}" onclick="return abrirTile(this)" title="${esc(x.nome)}${x.port?' · porta '+esc(x.port):''}${x.app&&!x.on?' (parado: clique para iniciar)':''}">
  ${x.link?`<button class="rm" data-id="${esc(x.link)}" onclick="event.preventDefault();event.stopPropagation();delLink(this.dataset.id)" title="Remover atalho">✕</button>`:''}
  <div class="sq">${ic}${x.app?`<span class="led${x.on?' on':''}"></span>`:''}</div><div class="nm">${esc(x.nome)}</div></a>`}).join('');arrastar()}
function irPag(i){pag=i;if(ultimo)desenharInicio(ultimo)}
function pagina(dl){const np=Math.max(1,Math.ceil((tileIds.length+1)/POR));irPag((pag+dl+np)%np)}
(()=>{let x0=null;const g=$('tiles');g.addEventListener('touchstart',e=>{x0=e.touches[0].clientX},{passive:true});
 g.addEventListener('touchend',e=>{if(x0==null)return;const dx=e.changedTouches[0].clientX-x0;x0=null;if(Math.abs(dx)>60)pagina(dx<0?1:-1)},{passive:true})})();
function desenharDev(){const d=ultimo;if(!d)return;const s=d.sistema,ips=s.ips||{},dk=s.disks[0],dp=dk?pct(dk.used,dk.total):0;
 const inst=d.apps.filter(a=>a.installed),run=inst.filter(a=>a.running).length;
 const logos=inst.filter(a=>a.web).slice(0,6).map(a=>`<i>${a.logo?`<img src="${LOGOS}${a.logo}" alt="">`:''}</i>`).join('');
 const h=`<div class="prev" style="background-image:${esc(document.body.style.backgroundImage)}"><b>${esc($('greet').textContent)}</b>
  <div class="r" style="grid-template-columns:repeat(3,1fr)"><i></i><i></i><i></i></div><div class="r a" style="grid-template-columns:repeat(6,1fr)">${logos}</div><div class="dk"></div></div>
  <h2 style="margin:4px 0 0;font-size:20px">CellOS${UI.nome?` <span style="color:var(--muted);font-weight:400">de ${esc(UI.nome)}</span>`:''}</h2>
  <div class="spec"><div><span>Rodando</span><b>CellOS ${esc(s.versao)}</b></div><div><span>Sistema</span><b>${esc(s.os)}</b></div>
  <div><span>Aparelho</span><b>Galaxy S22 · ${esc(s.arch)}</b></div><div><span>IP local</span><b>${esc(ips.lan||'—')}</b></div>
  <div><span>Tailscale</span><b>${esc(ips.tailscale||'desligado')}</b></div><div><span>Ligado há</span><b>${dur(s.uptime)}</b></div>
  <div><span>Apps</span><b>${run} de ${inst.length} rodando</b></div></div>
  ${dk?`<div class="spec" style="padding:12px 14px"><div style="padding:0 0 4px;border:0"><span>Armazenamento</span><b>${fmt(dk.used)} / ${fmt(dk.total)}</b></div><div class="wbar"><i style="width:${dp}%"></i></div></div>`:''}
  <button class="dan" style="width:100%" onclick="sair()">Sair do painel</button>`;
 if(h!==devH){devH=h;$('devsum').innerHTML=h}}
async function monitorar(){if($('monitor').hidden)return;let d;try{d=await api('/api/monitor')}catch(e){return}
 if($('monitor').hidden)return;const m=d.mem||{},soma=d.apps.reduce((t,a)=>t+a.mem,0)+d.painel.mem,mx=Math.max(1,...d.apps.map(a=>a.mem));
 const rp=m.total?pct(m.used,m.total):0,cpu=d.apps.reduce((t,a)=>t+(a.cpu||0),0)+(d.painel.cpu||0);
 $('msum').innerHTML=`<div class="card"><div class="note">Memória do celular</div><div class="v">${fmt(m.used)} <span class="note">de ${fmt(m.total)}</span></div>
  <div class="wbar" style="background:var(--line)"><i class="${rp>90?'hot':''}" style="width:${rp}%;background:linear-gradient(90deg,#38bdf8,#6366f1);box-shadow:none"></i></div>
  <div class="note" style="margin-top:8px">Inclui o Android e os outros apps do celular.</div></div>
  <div class="card"><div class="note">Usado pelos apps do painel</div><div class="v">${fmt(soma)}</div><div class="note" style="margin-top:6px">${d.apps.length} rodando · painel ${fmt(d.painel.mem)}</div></div>
  <div class="card"><div class="note">CPU dos apps do painel</div><div class="v">${d.apps.some(a=>a.cpu!=null)?cpu.toFixed(1)+'%':'medindo…'}</div><div class="note" style="margin-top:6px">do processador inteiro (${(ultimo&&ultimo.sistema.cores)||8} núcleos)</div></div>`;
 const ic=a=>a.logo?`<img src="${LOGOS}${a.logo}" alt="" data-e="${esc(a.icon)}" onerror="this.replaceWith(this.dataset.e)">`:esc(a.icon);
 $('mlist').innerHTML=d.apps.length?d.apps.map(a=>{const p=Math.round(100*a.mem/mx);
  return `<div class="mrow"><div class="ic">${ic(a)}</div><div><div class="nm">${esc(a.name)}</div><div class="note">${a.procs} processo${a.procs===1?'':'s'}${a.web?' · porta '+a.port:''}</div></div>
  <div class="mb"><span>${fmt(a.mem)}</span><i><b class="${a.mem>1.5*2**30?'hot':''}" style="width:${p}%"></b></i></div>
  <div class="cp">${a.cpu==null?'—':a.cpu.toFixed(1)+'%'}<div class="note">CPU</div></div>
  <div class="bt">${a.web?`<button data-id="${esc(a.id)}" onclick="abrirApp(this.dataset.id)">Abrir</button>`:''}<button class="dan" data-id="${esc(a.id)}" data-n="${esc(a.name)}" onclick="pararMon(this.dataset.id,this.dataset.n)">Parar</button></div></div>`}).join('')
  :'<div class="sub">Nenhum app rodando.</div>';
 $('mph').style.display=$('mpar').style.display=d.parados.length?'':'none';
 $('mpar').innerHTML=d.parados.map(a=>`<div class="mrow off"><div class="ic">${ic(a)}</div><div class="nm">${esc(a.name)}</div>
  <div class="bt"><button class="pri" data-id="${esc(a.id)}" onclick="iniciarMon(this.dataset.id)">Iniciar</button></div></div>`).join('')}
async function pararMon(id,n){if(!await confirmar('Parar '+n+'?','Ele fica desligado até você iniciar de novo, inclusive depois de reiniciar o celular.','Parar','⏹️'))return;
 toast('Parando '+n+'…',1);try{await post('/api/apps',{id,acao:'parar'});toast(n+' parado',1)}catch(e){toast(e.message)}monitorar();atualizar()}
async function iniciarMon(id){try{await post('/api/apps',{id,acao:'iniciar'});toast('Iniciando…',1)}catch(e){toast(e.message)}setTimeout(()=>{monitorar();atualizar()},1500)}
setInterval(monitorar,2000);
let rdApp=null;
async function abrirRedef(id){const a=ultimo.apps.find(x=>x.id===id);rdApp=id;$('rdt').textContent='Redefinir senha · '+a.name;
 ['rd1','rd2','rdp'].forEach(x=>$(x).value='');$('rdu').innerHTML='<option>Carregando usuários…</option>';$('rdn').textContent='';$('rdok').disabled=true;
 $('redef').style.display='flex';
 try{const d=await api('/api/apps/contas?id='+q(id));if(!d.usuarios.length){$('rdu').innerHTML='<option>Nenhum usuário criado ainda</option>';return}
  $('rdu').innerHTML=d.usuarios.map(u=>`<option>${esc(u)}</option>`).join('');$('rdok').disabled=false;
  $('rdn').textContent='Mínimo de '+d.min+' caracteres.'+(id==='nextcloud'?' O Nextcloud também recusa senhas muito comuns.':'')+
   (a.running&&id!=='nextcloud'?' O app reinicia sozinho por alguns segundos.':'');$('rd1').focus()}
 catch(e){$('rdu').innerHTML='<option>Erro</option>';$('rdn').textContent=e.message}}
async function redefinir(){if($('rd1').value!==$('rd2').value)return toast('As duas senhas novas não são iguais');
 const u=$('rdu').value,b=$('rdok');b.disabled=true;b.textContent='Redefinindo…';
 try{await post('/api/apps/redefinir',{id:rdApp,usuario:u,senha:$('rd1').value,painel:$('rdp').value});
  $('redef').style.display='none';toast('Senha de '+u+' redefinida. Já pode entrar com a senha nova.',1);atualizar()}
 catch(e){toast(e.message)}finally{b.disabled=false;b.textContent='Redefinir senha'}}
function abrirTile(el){if(el.dataset.app&&el.dataset.on!=='1'){acao(el.dataset.app,'iniciar');toast('Iniciando o app… ele abre em alguns segundos.',1);return false}return true}
function desenhar(d){desenharInicio(d);
 const cats=['Todos',...new Set(d.apps.map(a=>a.cat))];if(!cats.includes(filtro))filtro='Todos';
 $('filtros').innerHTML=cats.map(c=>`<button class="${c===filtro?'on':''}" onclick="filtro='${c}';desenhar(ultimo)">${c}</button>`).join('');
 $('applist').innerHTML=d.apps.filter(a=>filtro==='Todos'||a.cat===filtro).map(a=>{let st,b='';
  if(a.installing){const pr=a.progress;st='<span class="pill">Instalando…</span>';
   const txt=pr==null?'Preparando…':pr>=100?'Download concluído, finalizando…':'Baixando… '+Math.floor(pr)+'%';
   b=`<div style="width:100%"><div class="bar"><i class="${pr==null?'ind':''}" style="width:${pr==null?30:pr}%"></i></div>
   <div class="sub">${txt}</div></div><button onclick="verLog('${a.id}')">Ver log</button>`}
  else if(!a.installed){st=a.failed?'<span class="pill err">Falhou</span>':'';b=`<button class="pri" onclick="${a.senha_min?`pedirSenha('${a.id}',1)`:`acao('${a.id}','instalar')`}">Instalar</button>`+(a.failed?`<button onclick="verLog('${a.id}')">Ver log</button>`:'')}
  else if(a.running){st='<span class="pill ok">Rodando</span>';b=`${a.web?`<a target="_blank" href="${appUrl(a)}"><button class="pri">Abrir</button></a>`:''}<button onclick="acao('${a.id}','parar')">Parar</button><button onclick="verLog('${a.id}')">Log</button>`}
  else{st='<span class="pill">Parado</span>';b=`<button class="pri" onclick="acao('${a.id}','iniciar')">Iniciar</button><button onclick="verLog('${a.id}')">Log</button><button class="dan" onclick="acao('${a.id}','desinstalar')">Desinstalar</button>`}
  const esq=a.contas&&a.installed?`<button onclick="abrirRedef('${a.id}')">🔑 Esqueci a senha</button>`:'';if(esq)b=esq+b;
  const troca=a.senha_min&&a.installed?`<button onclick="pedirSenha('${a.id}')">${a.senha?'Trocar':'🔑 Definir senha'}</button>`:'';
  if(a.senha)b=`<div class="senha">🔑 Senha: <code>${esc(a.senha)}</code><button data-s="${esc(a.senha)}" onclick="copiar(this.dataset.s)">Copiar</button>${troca}</div>`+b;
  else if(troca)b=`<div class="senha">${troca}</div>`+b;
  if(a.custom&&!a.running&&!a.installing)b+=`<button class="dan" onclick="removerApp('${a.id}')">Remover da loja</button>`;
  const lg=a.logo?`<img src="${LOGOS}${a.logo}" alt="" data-e="${esc(a.icon)}" onerror="this.parentNode.textContent=this.dataset.e">`:a.icon;
  return `<div class="card app"><div class="top"><div class="ic alg">${lg}</div><div><h3>${esc(a.name)}</h3>${st}${a.docker?` <span class="badge b-sky" title="Portado da imagem Docker ${esc(a.docker)}">🐳 Docker</span>`:''} <span class="note">${esc(a.cat)} · porta ${a.port}</span></div></div>
  <div class="sub">${esc(a.desc)}</div><div class="note">${esc(a.note)}</div><div class="btns">${b}</div></div>`}).join('')}
function arrastar(){let src=null;document.querySelectorAll('.acard[draggable]').forEach(t=>{
 t.ondragstart=e=>{src=t;t.classList.add('drag');e.dataTransfer.effectAllowed='move'};
 t.ondragend=()=>{t.classList.remove('drag');const vis=[...document.querySelectorAll('#tiles .acard[draggable]')].map(x=>x.dataset.id),off=pag*POR;
  const ordem=[...tileIds.slice(0,off),...vis,...tileIds.slice(off+vis.length)];
  if(JSON.stringify(ordem)!==JSON.stringify(UI.ordem)){salvarUI({ordem});toast('Ordem dos apps salva',1)}};
 t.ondragover=e=>{e.preventDefault();if(!src||src===t)return;const r=t.getBoundingClientRect();
  t.parentNode.insertBefore(src,e.clientX<r.left+r.width/2?t:t.nextSibling)}})}
let dlgRes=null;
function dlg(o){if(dlgRes)dlgFim(null);return new Promise(r=>{dlgRes=r;const ic=$('dlgic'),i=$('dlgin');
 ic.textContent=o.ic||(o.perigo?'🗑️':'✏️');ic.className='dlgic'+(o.perigo?' dan':'');
 $('dlgt').textContent=o.t;$('dlgx').textContent=o.x||'';$('dlgx').style.display=o.x?'':'none';
 i.style.display=o.campo?'':'none';i.value=o.valor||'';i.placeholder=o.ph||'';
 $('dlgok').textContent=o.ok||'OK';$('dlgok').className=o.perigo?'dan':'pri';$('dlg').style.display='flex';
 setTimeout(()=>{if(o.campo){i.focus();const k=i.value.lastIndexOf('.');i.setSelectionRange(0,k>0?k:i.value.length)}else $('dlgno').focus()},40)})}
function dlgFim(v){$('dlg').style.display='none';const r=dlgRes;dlgRes=null;if(r)r(v)}
$('dlgok').onclick=()=>dlgFim($('dlgin').style.display===''?$('dlgin').value.trim():true);
$('dlgno').onclick=()=>dlgFim(null);$('dlg').onclick=e=>{if(e.target===$('dlg'))dlgFim(null)};
$('dlgin').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('dlgok').click()}};
const confirmar=(t,x,ok,ic)=>dlg({t,x,ok,ic,perigo:1});
async function acao(id,ac){if(ac==='desinstalar'){const a=ultimo&&ultimo.apps.find(x=>x.id===id);
 if(!await confirmar('Desinstalar '+(a?a.name:'o app')+'?','Os dados e configurações deste app serão apagados do S22.','Desinstalar','📦'))return}
 try{await post('/api/apps',{id,acao:ac});setTimeout(atualizar,ac==='iniciar'?1500:300)}catch(e){toast(e.message)}}
function copiar(t){const ok=()=>toastOk('Senha copiada');
 if(navigator.clipboard&&window.isSecureContext)navigator.clipboard.writeText(t).then(ok);
 else{const x=document.createElement('textarea');x.value=t;document.body.appendChild(x);x.select();document.execCommand('copy');x.remove();ok()}}
function toastOk(m){toast(m,1)}
let senhaApp=null;
function pedirSenha(id,instalar){const a=ultimo.apps.find(x=>x.id===id);senhaApp={id,instalar};
 $('snt').textContent=(instalar?'Instalar ':'Senha do ')+a.name;$('sn1').value=$('sn2').value='';
 $('snmin').textContent=a.senha_min;$('sngerar').style.display=instalar?'':'none';
 $('snok').textContent=instalar?'Instalar com essa senha':'Salvar senha';$('novasenha').style.display='flex';$('sn1').focus()}
async function salvarSenha(gerar){const {id,instalar}=senhaApp;
 try{if(!gerar){if($('sn1').value!==$('sn2').value)return toast('As duas senhas não são iguais');
   await post('/api/apps/senha',{id,senha:$('sn1').value})}
  if(instalar)await post('/api/apps',{id,acao:'instalar'});
  $('novasenha').style.display='none';toast(instalar?'Instalando…':'Senha trocada',1);atualizar()}catch(e){toast(e.message)}}
function abrirPhp(){const usadas=new Set((ultimo?ultimo.apps:[]).map(a=>a.port));let p=8100;while(usadas.has(p))p++;
 $('phporta').value=p;$('phnome').value=$('phic').value='';$('phpasta').value='home/sites/';$('novophp').style.display='flex';$('phnome').focus()}
function sugerirPasta(){const v=$('phpasta').value;if(v===''||/^home\/sites\/[a-z0-9-]*$/.test(v))
 $('phpasta').value='home/sites/'+$('phnome').value.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'').replace(/[^a-z0-9]+/g,'-').replace(/^-|-$/g,'')}
async function criarPhp(){try{await post('/api/apps/php',{nome:$('phnome').value,icone:$('phic').value,porta:$('phporta').value,pasta:$('phpasta').value});
 $('novophp').style.display='none';filtro='Sites PHP';toast('Site criado e iniciado',1);atualizar()}catch(e){toast(e.message)}}
async function criarApp(){try{await post('/api/apps/custom',{nome:$('canome').value,icone:$('caic').value,porta:$('caporta').value,
 desc:$('cadesc').value,instalar:$('cainst').value,iniciar:$('castart').value});
 ['canome','caic','caporta','cadesc','cainst','castart'].forEach(x=>$(x).value='');$('novoapp').style.display='none';filtro='Personalizados';atualizar()}
 catch(e){toast(e.message)}}
async function removerApp(id){if(!await confirmar('Remover este app?','Ele sai da loja e os dados dele são apagados.','Remover'))return;
 try{await post('/api/apps/custom/remove',{id});atualizar()}catch(e){toast(e.message)}}
async function verLog(id){logAtual=id;$('modal').style.display='flex';$('mt').textContent='Log: '+id;
 try{const r=await api('/api/apps/log?id='+id);const p=$('mp');const fim=p.scrollTop+p.clientHeight>=p.scrollHeight-20;
  p.textContent=r.log;if(fim)p.scrollTop=p.scrollHeight}catch(e){toast(e.message)}}
function fecharLog(){logAtual=null;$('modal').style.display='none'}
setInterval(()=>{if(logAtual)verLog(logAtual)},3000);

/* ---------- arquivos, galeria e player ---------- */
function trocarModo(){modo=modo==='lista'?'galeria':'lista';localStorage.modo=modo;desenharArquivos()}
let abrirN=0;
async function abrir(p){const n=++abrirN;let erro='',novos=[];
 const esp=setTimeout(()=>{if(n===abrirN)$('flist').innerHTML='<div class="sub">Abrindo a pasta…</div>'},400);
 try{novos=await api('/api/files?path='+q(p))}catch(e){erro=e.message}
 clearTimeout(esp);if(n!==abrirN)return;itens=novos;cwd=p;
 const parts=p?p.split('/'):[];let c='<span data-p="" onclick="abrir(this.dataset.p)">Início</span>';
 parts.forEach((x,i)=>{c+=' / <span data-p="'+esc(parts.slice(0,i+1).join('/'))+'" onclick="abrir(this.dataset.p)">'+esc(x)+'</span>'});
 $('crumbs').innerHTML=c;
 if(erro){midias=[];$('flist').innerHTML='<div style="padding:34px 12px;text-align:center"><div style="font-size:38px">🔒</div><b>Não deu para abrir esta pasta</b>'+
  '<div class="sub" style="margin:8px auto 16px;max-width:460px">'+esc(erro)+'</div><button class="pri" onclick="abrir(cwd)">Tentar de novo</button> <button onclick="abrir(\'\')">Ver outras pastas</button></div>';return}
 desenharArquivos()}
function tipo(n){return IMG.test(n)?'img':VID.test(n)?'vid':AUD.test(n)?'aud':null}
function desenharArquivos(){const p=cwd,raiz=!p;$('vmode').textContent=modo==='lista'?'🖼️ Galeria':'📋 Lista';
 const full=it=>(p?p+'/':'')+it.name;midias=itens.filter(it=>!it.dir&&tipo(it.name)).map(it=>({p:full(it),n:it.name,t:tipo(it.name)}));
 if(!itens.length){$('flist').innerHTML='<div class="sub">Pasta vazia</div>';return}
 if(modo==='galeria'){$('flist').innerHTML='<div class="gal">'+itens.map(it=>{const f=esc(full(it)),t=it.dir?null:tipo(it.name);
  const inner=t==='img'?`<img loading="lazy" src="/api/raw?path=${q(full(it))}">`:t==='vid'?`<div class="big">🎬</div>${esc(it.name)}<div class="play">▶</div>`
   :`<div class="big">${it.dir?'📂':t==='aud'?'🎵':'📄'}</div>${esc(it.name)}`;
  return `<div class="gi" data-p="${f}" data-d="${it.dir?1:0}" onclick="clicar(this)" title="${esc(it.name)}">${inner}</div>`}).join('')+'</div>';return}
 $('flist').innerHTML='<table><thead><tr><th>Nome</th><th>Tamanho</th><th>Modificado</th><th></th></tr></thead><tbody>'+itens.map(it=>{const f=esc(full(it));
  const t=it.dir?null:tipo(it.name),ic=it.dir?'📂':t==='img'?'🖼️':t==='vid'?'🎬':t==='aud'?'🎵':'📄';
  const dt=it.mtime?new Date(it.mtime*1000).toLocaleString('pt-BR'):'';
  return `<tr><td class="n" data-p="${f}" data-d="${it.dir?1:0}" onclick="clicar(this)">${ic} ${esc(it.name)}</td><td>${it.dir?'':fmt(it.size)}</td><td>${dt}</td>
  <td class="a">${raiz?'':`${it.dir?'':`<button data-p="${f}" onclick="baixar(this.dataset.p)">Baixar</button>`}<button data-p="${f}" onclick="renomear(this.dataset.p)">Renomear</button><button class="dan" data-p="${f}" onclick="apagar(this.dataset.p)">Apagar</button>`}</td></tr>`}).join('')+'</tbody></table>'}
function clicar(el){const p=el.dataset.p;if(el.dataset.d==='1')return abrir(p);const i=midias.findIndex(m=>m.p===p);if(i>=0)return mostrar(i);
 if(/\.(txt|log|md|json|ya?ml|conf|ini|sh|py|js|css|html|csv|pdf)$/i.test(p))return window.open('/api/raw?path='+q(p),'_blank');baixar(p)}
function mostrar(i){vi=(i+midias.length)%midias.length;const m=midias[vi],src='/api/raw?path='+q(m.p);$('viewer').style.display='flex';
 $('vname').textContent=`${m.n}  (${vi+1} de ${midias.length})`;
 $('vbody').innerHTML=(m.t==='img'?`<img src="${src}">`:m.t==='vid'?`<video src="${src}" controls autoplay playsinline></video>`
  :`<div style="text-align:center;color:#fff"><div style="font-size:90px">🎵</div><p>${esc(m.n)}</p><audio src="${src}" controls autoplay></audio></div>`)+
  (midias.length>1?'<button class="nav2 l" onclick="mostrar(vi-1)">‹</button><button class="nav2 r" onclick="mostrar(vi+1)">›</button>':'');
 const a=$('vbody').querySelector('audio,video');if(a&&m.t==='aud')a.onended=()=>{const n=midias.findIndex((x,j)=>j>vi&&x.t==='aud');if(n>0)mostrar(n)}}
function fecharViewer(){$('viewer').style.display='none';$('vbody').innerHTML=''}
document.addEventListener('keydown',e=>{if($('viewer').style.display!=='flex')return;
 if(e.key==='Escape')fecharViewer();if(e.key==='ArrowLeft')mostrar(vi-1);if(e.key==='ArrowRight')mostrar(vi+1)});
let tx=null;$('vbody').addEventListener('touchstart',e=>tx=e.touches[0].clientX);
$('vbody').addEventListener('touchend',e=>{if(tx==null)return;const dx=e.changedTouches[0].clientX-tx;if(Math.abs(dx)>60)mostrar(vi+(dx<0?1:-1));tx=null});
function baixar(p){location.href='/api/download?path='+q(p)}
async function novaPasta(){if(!cwd)return toast('Entre em uma pasta primeiro');const n=await dlg({t:'Nova pasta',ic:'📁',campo:1,ph:'Nome da pasta',ok:'Criar'});if(!n)return;
 try{await post('/api/mkdir',{path:cwd,name:n});abrir(cwd)}catch(e){toast(e.message)}}
async function renomear(p){const atual=p.split('/').pop();const n=await dlg({t:'Renomear',x:atual,ic:'✏️',campo:1,valor:atual,ok:'Renomear'});if(!n||n===atual)return;
 try{await post('/api/rename',{path:p,name:n});abrir(cwd)}catch(e){toast(e.message)}}
async function apagar(p){if(!await confirmar('Apagar "'+p.split('/').pop()+'"?','Isso não pode ser desfeito.','Apagar'))return;
 try{await post('/api/delete',{path:p});abrir(cwd)}catch(e){toast(e.message)}}
$('up').onchange=async ev=>{if(!cwd){toast('Entre em uma pasta primeiro');return}const fs=[...ev.target.files];
 for(let i=0;i<fs.length;i++){$('upst').textContent=`Enviando ${i+1} de ${fs.length}: ${fs[i].name}`;
  try{await api('/api/upload?path='+q(cwd)+'&name='+q(fs[i].name),{method:'POST',body:fs[i]})}catch(e){toast(fs[i].name+': '+e.message)}}
 $('upst').textContent='';ev.target.value='';abrir(cwd)};

/* ---------- loja Umbrel ---------- */
const UCAT={ai:'IA',automation:'Automação',bitcoin:'Bitcoin',crypto:'Cripto',developer:'Desenvolvimento',files:'Arquivos',
 finance:'Finanças',media:'Mídia',networking:'Rede',social:'Social',outros:'Outros'};
const UGAL='https://getumbrel.github.io/umbrel-apps-gallery/';
let UMB=null,ucat='Todas',uTimer=null;
async function carregarUmbrel(){try{UMB=await api('/api/umbrel');desenharUmbrel();
 clearTimeout(uTimer);if(UMB.loading&&!$('umbrel').hidden)uTimer=setTimeout(carregarUmbrel,2000)}catch(e){toast(e.message)}}
async function atualizarUmbrel(){try{await post('/api/umbrel/atualizar',{});carregarUmbrel()}catch(e){toast(e.message)}}
function desenharUmbrel(){if(!UMB)return;const cat=UMB.catalogo;
 const status=UMB.loading?`Baixando o catálogo do Umbrel… ${UMB.feitos} de ${UMB.total||'?'}`:UMB.erro?esc(UMB.erro):'';
 if(!cat){$('uinfo').innerHTML=status||'Carregando…';$('ulist').innerHTML='';$('ucats').innerHTML='';return}
 const apps=cat.apps,mapa=UMB.mapa,cats=['Todas',...[...new Set(apps.map(a=>a.category))].sort()];
 $('ucats').innerHTML=cats.map(c=>`<button class="${c===ucat?'on':''}" data-c="${esc(c)}" onclick="ucat=this.dataset.c;desenharUmbrel()">${esc(UCAT[c]||c)}</button>`).join('');
 const busca=$('ubusca').value.trim().toLowerCase(),so=$('usos22').checked;
 const lista=apps.filter(a=>(ucat==='Todas'||a.category===ucat)&&(!so||mapa[a.id])&&
  (!busca||(a.name+' '+a.tagline+' '+a.id).toLowerCase().includes(busca))).sort((a,b)=>(mapa[b.id]?1:0)-(mapa[a.id]?1:0));
 const nS22=apps.filter(a=>mapa[a.id]).length;
 $('uinfo').innerHTML=(status?status+' · ':'')+`${apps.length} apps na loja do Umbrel, <b>${nS22}</b> rodam no seu S22. Mostrando ${lista.length}.`+
  ` <span class="note">Catálogo de ${new Date(cat.updated*1000).toLocaleDateString('pt-BR')}.</span>`;
 $('ulist').innerHTML=lista.map(a=>`<div class="card uapp" data-id="${esc(a.id)}" onclick="detalheUmbrel(this.dataset.id)">
  <img loading="lazy" src="${UGAL}${q(a.id)}/icon.svg" onerror="this.style.visibility='hidden'"><div><h3>${esc(a.name)}</h3><div class="sub">${esc(a.tagline)}</div>
  ${mapa[a.id]?'<span class="pill ok">Roda no S22</span>':'<span class="pill">Precisa de Docker</span>'}</div></div>`).join('')}
function botaoUmbrel(a){const id=UMB.mapa[a.id];
 if(!id)return`<div class="sub" style="margin:0">⚠️ Este app só existe como container Docker, que o Android sem root não consegue rodar.</div>`;
 const s=ultimo&&ultimo.apps.find(x=>x.id===id);if(!s)return'';
 if(s.installing)return`<button onclick="aba('apps');fecharUmbrel()">Instalando… ver progresso</button>`;
 if(s.running)return`<a target="_blank" href="${appUrl(s)}"><button class="pri">Abrir</button></a>`;
 if(s.installed)return`<button class="pri" onclick="acao('${id}','iniciar');fecharUmbrel()">Iniciar</button>`;
 return`<button class="pri" onclick="acao('${id}','instalar');aba('apps');fecharUmbrel()">Instalar no S22</button>`}
function detalheUmbrel(id){const a=UMB.catalogo.apps.find(x=>x.id===id);if(!a)return;
 $('udbody').innerHTML=`<div class="tools" style="margin:0"><div class="udh" style="flex:1"><img src="${UGAL}${q(a.id)}/icon.svg">
  <div><h2>${esc(a.name)}</h2><div class="sub">${esc(a.developer)} · ${esc(UCAT[a.category]||a.category)}</div></div></div>
  <button onclick="fecharUmbrel()">✕</button></div>
  <div class="row">${botaoUmbrel(a)}${/^https?:\/\//i.test(a.website||'')?`<a target="_blank" rel="noopener" href="${esc(a.website)}"><button>Site do app</button></a>`:''}
  <a target="_blank" rel="noopener" href="https://apps.umbrel.com/app/${q(a.id)}"><button>Ver na loja do Umbrel</button></a></div>
  ${a.gallery&&a.gallery.length?`<div class="ugal">${a.gallery.map(g=>`<img loading="lazy" src="${UGAL}${q(a.id)}/${q(g)}">`).join('')}</div>`:''}
  <b>${esc(a.tagline)}</b><div class="udesc">${esc(a.description)}</div>`;$('udet').style.display='flex'}
function fecharUmbrel(){$('udet').style.display='none'}
$('udet').onclick=e=>{if(e.target.id==='udet')fecharUmbrel()};

/* ---------- terminal ---------- */
let term=null,fit=null,termId=null,termPos=0,pend='',penT=null,termGen=0;
function carregar(src,css){return new Promise((ok,err)=>{const el=document.createElement(css?'link':'script');
 if(css){el.rel='stylesheet';el.href=src}else el.src=src;el.onload=ok;el.onerror=err;document.head.appendChild(el)})}
async function iniciarTerminal(){if(term)return;
 try{await carregar('https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/css/xterm.css',1);
  await carregar('https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/lib/xterm.min.js');
  await carregar('https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/lib/addon-fit.min.js')}
 catch(e){$('termbox').innerHTML='<div class="sub" style="padding:12px">Não consegui carregar o terminal. O navegador precisa de internet na primeira vez.</div>';return}
 term=new Terminal({cursorBlink:true,fontSize:14,fontFamily:'Menlo,Consolas,monospace',theme:{background:'#0c101a'}});
 fit=new FitAddon.FitAddon();term.loadAddon(fit);term.open($('termbox'));fit.fit();
 term.onData(d=>{pend+=d;if(!penT)penT=setTimeout(enviarTeclas,12)});
 term.onResize(({cols,rows})=>{if(termId)post('/api/term/resize',{id:termId,cols,rows}).catch(()=>{})});
 window.addEventListener('resize',()=>{if(!$('terminal').hidden)fit.fit()});
 termId=sessionStorage.termId||null;termPos=0;if(!termId)await abrirSessao();else lerTerminal(termGen)}
async function enviarTeclas(){const d=pend;pend='';penT=null;if(!termId||!d)return;try{await post('/api/term/write',{id:termId,data:d})}catch(e){}}
async function abrirSessao(){try{const r=await post('/api/term/open',{});termId=r.id;sessionStorage.termId=termId;termPos=0;
 await post('/api/term/resize',{id:termId,cols:term.cols,rows:term.rows});lerTerminal(++termGen);term.focus()}
 catch(e){term.write('\r\n'+e.message+'\r\n')}}
async function lerTerminal(gen){while(termId&&gen===termGen){try{const r=await api(`/api/term/read?id=${q(termId)}&pos=${termPos}`);
  if(gen!==termGen)return;if(r.data)term.write(Uint8Array.from(atob(r.data),c=>c.charCodeAt(0)));termPos=r.pos;
  if(!r.alive){term.write('\r\n\x1b[33m[sessão encerrada — clique em Nova sessão]\x1b[0m\r\n');termId=null;delete sessionStorage.termId;return}}
 catch(e){if(e.message==='Terminal não encontrado'){termId=null;delete sessionStorage.termId;term.reset();return abrirSessao()}
  await new Promise(r=>setTimeout(r,2000))}}}
async function novoTerminal(){if(!term)return iniciarTerminal();if(termId)post('/api/term/close',{id:termId}).catch(()=>{});
 termGen++;termId=null;term.reset();await abrirSessao()}

async function sair(){await post('/api/logout',{});location.reload()}
carregarUI();atualizar();setInterval(atualizar,2000);
</script></body></html>"""

# ---------------------------------------------------------------- início

def main():
    if len(sys.argv) > 1 and sys.argv[1] == "senha":
        set_password_cli()
        return
    if "hash" not in load_config():
        print("Nenhuma senha definida. Rode primeiro:  python3 painel.py senha")
        sys.exit(1)
    os.makedirs(APPS_DIR, exist_ok=True)
    port = int(os.environ.get("PAINEL_PORTA") or load_config().get("porta", 8080))
    threading.Thread(target=cpu_loop, daemon=True).start()
    threading.Thread(target=term_sweeper, daemon=True).start()
    for i in load_config().get("auto", []):
        if i in catalog():
            try:
                start_app(i, remember=False)
            except Exception as e:
                print(f"Não consegui iniciar {i}: {e}")
    class Server(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            # navegador que fecha a conexão no meio (ex.: pular trecho de vídeo) não é erro
            if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, TimeoutError)):
                return
            super().handle_error(request, client_address)

    srv = Server(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    print(f"CellOS {VERSION} rodando na porta {port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
