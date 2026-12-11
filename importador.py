"""Importador de imagens Docker para o Painel S22 (sem Docker).

Baixa uma imagem ARM64 direto do registro (Docker Hub, GHCR, etc.), monta as camadas
numa pasta (rootfs) e roda o app com proot. Só usa a biblioteca padrão do Python.
"""
import json
import os
import re
import shutil
import stat
import tarfile
import urllib.error
import urllib.parse
import urllib.request

UA = {"User-Agent": "painel-s22-importador"}
ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


class ErroImagem(Exception):
    pass


def parse_ref(ref):
    """'louislam/uptime-kuma:2' -> ('registry-1.docker.io', 'louislam/uptime-kuma', '2')."""
    ref = ref.strip()
    if not ref or not re.fullmatch(r"[a-z0-9][a-z0-9._/:@-]*", ref.lower()) or ".." in ref:
        raise ErroImagem("Nome de imagem inválido")
    tag = "latest"
    if "@" in ref:
        ref, tag = ref.split("@", 1)
    else:
        nome = ref.rsplit("/", 1)[-1]
        if ":" in nome:
            ref, tag = ref.rsplit(":", 1)
    partes = ref.split("/")
    if len(partes) > 1 and ("." in partes[0] or ":" in partes[0] or partes[0] == "localhost"):
        host, repo = partes[0], "/".join(partes[1:])
    else:
        host, repo = "docker.io", ref
    if host in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        host = "registry-1.docker.io"
        if "/" not in repo:
            repo = "library/" + repo
    return host, repo.lower(), tag


def _abrir(url, headers=None, timeout=60):
    return urllib.request.urlopen(urllib.request.Request(url, headers={**UA, **(headers or {})}), timeout=timeout)


class Registro:
    def __init__(self, host, repo):
        self.host, self.repo, self.tok = host, repo, None

    def _token(self, www):
        m = dict(re.findall(r'(\w+)="([^"]*)"', www or ""))
        if "realm" not in m:
            raise ErroImagem("O registro pediu um login que não sei fazer")
        q = urllib.parse.urlencode({k: v for k, v in (("service", m.get("service")),
                                                      ("scope", f"repository:{self.repo}:pull")) if v})
        d = json.loads(_abrir(m["realm"] + "?" + q).read())
        self.tok = d.get("token") or d.get("access_token")

    def get(self, caminho, accept=ACCEPT, stream=False):
        url = f"https://{self.host}/v2/{self.repo}/{caminho}"
        for tentativa in range(2):
            h = {"Accept": accept}
            if self.tok:
                h["Authorization"] = "Bearer " + self.tok
            try:
                r = _abrir(url, h, timeout=120)
                return r if stream else r.read()
            except urllib.error.HTTPError as e:
                if e.code == 401 and tentativa == 0:
                    self._token(e.headers.get("WWW-Authenticate"))
                    continue
                if e.code == 404:
                    raise ErroImagem("Imagem ou versão não encontrada no registro")
                raise ErroImagem(f"O registro respondeu erro {e.code}")
        raise ErroImagem("Não consegui autorizar o download da imagem")


def inspecionar(ref):
    """Lê o manifesto ARM64 e a configuração da imagem, sem baixar as camadas."""
    host, repo, tag = parse_ref(ref)
    reg = Registro(host, repo)
    m = json.loads(reg.get(f"manifests/{tag}"))
    if m.get("manifests"):
        esc = [x for x in m["manifests"] if x.get("platform", {}).get("os") == "linux"
               and x["platform"].get("architecture") == "arm64"]
        if not esc:
            archs = sorted({x.get("platform", {}).get("architecture", "?") for x in m["manifests"]})
            raise ErroImagem("Essa imagem não tem versão para o processador do S22 (ARM64). Tem: " + ", ".join(archs))
        m = json.loads(reg.get(f"manifests/{esc[0]['digest']}"))
    if "layers" not in m:
        raise ErroImagem("Formato de imagem antigo, não suportado")
    cfg = json.loads(reg.get(f"blobs/{m['config']['digest']}"))
    if cfg.get("architecture") not in (None, "arm64"):
        raise ErroImagem("Essa imagem só existe para " + str(cfg.get("architecture")) + ", não para ARM64")
    return reg, m, cfg.get("config", {})


# ---------- montagem das camadas com proteção contra caminhos fora do rootfs ----------

def _dentro(root, rel, seguir_ultimo=True, prof=0):
    """Resolve 'rel' dentro de 'root' seguindo symlinks como se root fosse '/'."""
    if prof > 40:
        raise ErroImagem("Links simbólicos demais na imagem")
    partes = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    atual = []
    for i, p in enumerate(partes):
        if p == "..":
            if atual:
                atual.pop()
            continue
        cand = os.path.join(root, *atual, p)
        ultimo = i == len(partes) - 1
        if os.path.islink(cand) and (seguir_ultimo or not ultimo):
            alvo = os.readlink(cand)
            base = [] if alvo.startswith("/") else list(atual)
            resto = "/".join(base + [alvo] + partes[i + 1:])
            return _dentro(root, resto, seguir_ultimo, prof + 1)
        atual.append(p)
    return os.path.join(root, *atual)


def _remover(caminho):
    if os.path.islink(caminho) or os.path.isfile(caminho):
        os.unlink(caminho)
    elif os.path.isdir(caminho):
        shutil.rmtree(caminho, ignore_errors=True)


class _Contador:
    def __init__(self, f, cb):
        self.f, self.cb = f, cb

    def read(self, n=-1):
        b = self.f.read(n)
        self.cb(len(b))
        return b


def _abrir_tar(stream):
    cab = stream.read(4)
    from io import BufferedReader, RawIOBase

    class Junto(RawIOBase):
        def __init__(self):
            self.pre = cab

        def readable(self):
            return True

        def readinto(self, b):
            if self.pre:
                n = min(len(b), len(self.pre))
                b[:n], self.pre = self.pre[:n], self.pre[n:]
                return n
            d = stream.read(len(b))
            b[:len(d)] = d
            return len(d)

    f = BufferedReader(Junto(), 1 << 20)
    if cab[:2] == b"\x1f\x8b":
        return tarfile.open(fileobj=f, mode="r|gz")
    if cab == b"\x28\xb5\x2f\xfd":
        try:
            from compression import zstd
        except ImportError:
            raise ErroImagem("Imagem comprimida com zstd: precisa de Python 3.14")
        return tarfile.open(fileobj=zstd.ZstdFile(f), mode="r|")
    return tarfile.open(fileobj=f, mode="r|")


def _limpo(nome):
    return re.sub(r"^(\./|/)+", "", nome).rstrip("/") if nome not in (".", "./", "/") else ""


def aplicar_camada(root, stream):
    novos = set()
    pastas = {"": root}  # pasta da imagem -> pasta real já resolvida e existente

    def pai(pasta):
        """Resolve a pasta (com cache: no UserLAnd cada chamada ao sistema custa caro)."""
        p = pastas.get(pasta)
        if p is None:
            p = _dentro(root, pasta)
            if not os.path.isdir(p):
                if os.path.lexists(p):
                    _remover(p)
                os.makedirs(p, exist_ok=True)
            pastas[pasta] = p
        return p

    with _abrir_tar(stream) as tf:
        for m in tf:
            nome = _limpo(m.name)
            if not nome:
                continue
            pasta, base = os.path.split(nome)
            if base == ".wh..wh..opq":
                d = pai(pasta)
                for x in os.listdir(d):
                    if os.path.join(pasta, x) not in novos:
                        _remover(os.path.join(d, x))
                pastas.clear()
                pastas[""] = root
                continue
            if base.startswith(".wh."):
                _remover(os.path.join(pai(pasta), base[4:]))
                pastas.clear()
                pastas[""] = root
                continue
            if base in ("..", "."):
                continue
            destino = os.path.join(pai(pasta), base)
            novos.add(nome)
            modo = m.mode & 0o7777
            if m.isdir():
                if nome not in pastas:
                    if os.path.islink(destino) or (os.path.lexists(destino) and not os.path.isdir(destino)):
                        _remover(destino)
                        pastas.clear()
                        pastas[""] = root
                    os.makedirs(destino, exist_ok=True)
                    pastas[nome] = destino
                if (modo | 0o700) & 0o777 != 0o755:
                    os.chmod(destino, (modo | 0o700) & 0o1777)
                continue
            if m.isreg():
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                try:
                    fd = os.open(destino, flags, (modo | 0o600) & 0o777)
                except OSError:
                    # já existe como link ou pasta: apaga e cria de novo (nunca segue o link)
                    _remover(destino)
                    pastas.clear()
                    pastas[""] = root
                    fd = os.open(destino, flags, (modo | 0o600) & 0o777)
                with tf.extractfile(m) as src, open(fd, "wb", closefd=True) as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                continue
            if os.path.lexists(destino):
                _remover(destino)
            pastas.pop(nome, None)
            if m.issym():
                os.symlink(m.linkname, destino)
                if any(k.startswith(nome + "/") for k in pastas):
                    pastas.clear()
                    pastas[""] = root
            elif m.islnk():
                origem = _dentro(root, _limpo(m.linkname), seguir_ultimo=False)
                # cópia em vez de hard link: no UserLAnd os hard links deixam pastas impossíveis de apagar
                if os.path.islink(origem):
                    os.symlink(os.readlink(origem), destino)
                elif os.path.isfile(origem):
                    shutil.copy2(origem, destino)
            # dispositivos, fifos e sockets são ignorados


def baixar(ref, dest, progresso=lambda feito, total, msg: None):
    """Baixa a imagem para dest/rootfs e grava dest/imagem.json. Retorna a configuração."""
    reg, man, cfg = inspecionar(ref)
    total = sum(l.get("size", 0) for l in man["layers"]) or 1
    tmp = dest + ".novo"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp + "/rootfs")
    feito = [0]

    def cb(n):
        feito[0] += n
        progresso(feito[0], total, None)

    for i, camada in enumerate(man["layers"], 1):
        progresso(feito[0], total, f"Camada {i} de {len(man['layers'])}")
        r = reg.get(f"blobs/{camada['digest']}", accept="*/*", stream=True)
        try:
            aplicar_camada(tmp + "/rootfs", _Contador(r, cb))
        finally:
            r.close()
    for f in ("etc/resolv.conf", "etc/hosts"):
        p = _dentro(tmp + "/rootfs", f, seguir_ultimo=False)
        if os.path.lexists(p):
            _remover(p)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
    with open(tmp + "/imagem.json", "w") as f:
        json.dump({"ref": ref, "config": cfg}, f, indent=1)
    if os.path.isdir(dest + "/rootfs"):
        shutil.rmtree(dest + "/rootfs", ignore_errors=True)
    os.makedirs(dest, exist_ok=True)
    os.replace(tmp + "/rootfs", dest + "/rootfs")
    os.replace(tmp + "/imagem.json", dest + "/imagem.json")
    shutil.rmtree(tmp, ignore_errors=True)
    progresso(total, total, "Pronto")
    return cfg


# O UserLAnd já roda dentro de um proot, e um segundo proot não funciona lá dentro.
# Por isso os apps rodam com o carregador (ld-linux) da própria imagem, que carrega as
# bibliotecas da imagem: veja RODAR no painel.py.

if __name__ == "__main__":
    import sys
    if len(sys.argv) != 4 or sys.argv[1] != "baixar":
        sys.exit("uso: importador.py baixar IMAGEM PASTA")
    ultimo = [-1.0]

    def mostrar(feito, total, msg):
        p = round(100 * feito / total, 1)
        if msg:
            print(msg, flush=True)
        if p - ultimo[0] >= 0.5 or p == 100:
            ultimo[0] = p
            print(f"Baixando a imagem {p}%", flush=True)

    try:
        print("Imagem: " + sys.argv[2], flush=True)
        cfg = baixar(sys.argv[2], sys.argv[3], mostrar)
    except ErroImagem as e:
        sys.exit("Erro: " + str(e))
