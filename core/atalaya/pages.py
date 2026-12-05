"""Publica la web de una app ([pages] del atalaya.toml) en una rama de GitHub Pages.

La rama lleva una sola versión de la web (sin historial: no crece con cada publicación), un `.nojekyll` y el sello
`atalaya-web.json` con la versión y la huella de la compilación. Si el sello publicado coincide con lo de aquí no
se sube nada. Una rama que ya existe y no tiene el sello no la publicó Atalaya: no se toca.

El token (ATALAYA_PUBLISH_TOKEN para el repo de releases; el de la CI para el propio repo) va en una cabecera solo
para ese comando y por el entorno: nunca en la URL, en .git/config ni en la línea de órdenes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .config import Config, Pages

STAMP = "atalaya-web.json"
BUNDLE = "atalaya-pages.zip"   # la web compilada viaja así de la fase de compilación a la de publicación
BOT = ("atalaya[bot]", "41898282+github-actions[bot]@users.noreply.github.com")


class PagesError(Exception):
    pass


@dataclass
class Result:
    published: bool   # False: lo publicado ya era esto
    url: str
    stamp: dict
    text: str


def target_repo(cfg: Config) -> str:
    assert cfg.pages is not None
    return cfg.pages.repo or cfg.releases_repo or cfg.code_repo


def remote_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def site_url(repo: str) -> str:
    owner, _, name = repo.partition("/")
    return f"https://{owner.lower()}.github.io/{name}/"


def token_for(cfg: Config, env: dict) -> str:
    """En otro repo (el de releases), el token de publicación; en el propio, el de la CI."""
    names = ["ATALAYA_PUBLISH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"]
    if target_repo(cfg) == cfg.code_repo:
        names = ["GITHUB_TOKEN", "GH_TOKEN", "ATALAYA_PUBLISH_TOKEN"]
    return next((env[n] for n in names if env.get(n)), "")


def fingerprint(folder: Path) -> str:
    """Huella del contenido (nombres y bytes), igual en cualquier sistema."""
    h = hashlib.sha256()
    for base, dirs, files in os.walk(folder):
        dirs.sort()
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in sorted(files):
            path = Path(base, name)
            rel = path.relative_to(folder).as_posix()
            if rel in (STAMP, ".nojekyll"):
                continue
            h.update(rel.encode())
            h.update(path.read_bytes())
    return h.hexdigest()[:16]


def site_dir(cfg: Config, cwd: str) -> Path:
    assert cfg.pages is not None
    folder = Path(cwd, cfg.pages.dir)
    if not (folder / "index.html").is_file():
        raise PagesError(f"falta {cfg.pages.dir}/index.html: la web no está compilada"
                         + (" (¿falla «build» de [pages]?)" if cfg.pages.build else
                            " (compílala en [[release.build]] o pon «build» en [pages])"))
    return folder


def pack(folder: Path, out: Path) -> Path:
    """Empaqueta la web compilada en un zip (un solo fichero: no depende de cómo trate la CI los ocultos)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(folder):
            dirs.sort()
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in sorted(files):
                path = Path(base, name)
                if not path.is_symlink():
                    z.write(path, path.relative_to(folder).as_posix())
    return out


def unpack(bundle: Path) -> Path:
    site = Path(tempfile.mkdtemp(prefix="atalaya-web-"))
    with zipfile.ZipFile(bundle) as z:
        for info in z.infolist():
            dest = (site / info.filename).resolve()
            if site.resolve() not in dest.parents and dest != site.resolve():
                raise PagesError(f"{BUNDLE}: ruta fuera de la web ({info.filename})")
        z.extractall(site)
    return site


def _git(args: list[str], cwd: str | Path, env: dict, token: str = "", check: bool = True) -> subprocess.CompletedProcess:
    env = dict(env)
    if token:
        n = int(env.get("GIT_CONFIG_COUNT") or 0)  # se añade a lo que ya hubiera, sin pisarlo
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "http.https://github.com/.extraheader",
                    f"GIT_CONFIG_VALUE_{n}": f"AUTHORIZATION: basic {basic}"})
    env["GIT_TERMINAL_PROMPT"] = "0"
    out = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                         errors="replace", env=env)
    if check and out.returncode != 0:
        raise PagesError(f"git {args[0]}: {(out.stderr or out.stdout).strip()[-400:]}")
    return out


def published_stamp(remote: str, branch: str, env: dict, token: str = "") -> tuple[bool, dict | None]:
    """(la rama existe, su sello). Sello None: la rama no tiene atalaya-web.json (no la publicó Atalaya)."""
    # en una carpeta aparte: el clon de la CI ya lleva su propia cabecera de GitHub y dos juntas dan un 400
    tmp = tempfile.mkdtemp(prefix="atalaya-sello-")
    try:
        _git(["init", "-q"], tmp, env)
        heads = _git(["ls-remote", "--heads", remote, f"refs/heads/{branch}"], tmp, env, token).stdout
        if not heads.strip():
            return False, None
        _git(["fetch", "-q", "--depth", "1", remote, f"refs/heads/{branch}"], tmp, env, token)
        show = _git(["show", f"FETCH_HEAD:{STAMP}"], tmp, env, check=False)
        if show.returncode != 0:
            return True, None
        try:
            stamp = json.loads(show.stdout)
        except ValueError:
            stamp = {}
        return True, stamp if isinstance(stamp, dict) else {}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def publish_site(site: Path, repo: str, branch: str, version: str, *, token: str = "", env: dict | None = None,
                 dry_run: bool = False, remote: str | None = None) -> Result:
    """Sube la carpeta «site» (se modifica: sello y .nojekyll) a la rama, si no es ya lo publicado."""
    env = dict(env if env is not None else os.environ)
    remote = remote or remote_url(repo)
    url = site_url(repo)
    if not (site / "index.html").is_file():
        raise PagesError("la web no tiene index.html")
    stamp = {"version": version, "fingerprint": fingerprint(site)}
    exists, current = published_stamp(remote, branch, env, token)
    if exists and current is None:
        raise PagesError(f"la rama {branch} de {repo} ya existe y no la publicó Atalaya (no tiene {STAMP}): "
                         "no se sobrescribe. Bórrala o pon otra «branch» en [pages]")
    if current == stamp:
        return Result(False, url, stamp, f"La web {version} · {stamp['fingerprint']} ya está publicada en {url}")
    if dry_run:
        return Result(False, url, stamp, f"(prueba) Se publicaría la web {version} · {stamp['fingerprint']} en {url}")
    if not token and remote.startswith("https://"):
        raise PagesError("hay una web nueva y falta el token (ATALAYA_PUBLISH_TOKEN, o el de la CI en el propio repo)")
    (site / ".nojekyll").write_bytes(b"")
    (site / STAMP).write_text(json.dumps(stamp, ensure_ascii=False), encoding="utf-8")
    shutil.rmtree(site / ".git", ignore_errors=True)
    try:
        _git(["init", "-q", "-b", branch], site, env)
        _git(["add", "-A", "-f"], site, env)
        _git(["-c", f"user.name={BOT[0]}", "-c", f"user.email={BOT[1]}", "commit", "-q", "-m",
              f"chore(web): {version or 'web'} · {stamp['fingerprint']}"], site, env)
        _git(["push", "-q", "-f", remote, f"HEAD:refs/heads/{branch}"], site, env, token)
    finally:
        shutil.rmtree(site / ".git", ignore_errors=True)
    return Result(True, url, stamp, f"Web {version} · {stamp['fingerprint']} publicada en {url}")


def publish(cfg: Config, source: Path, version: str, *, env: dict | None = None, dry_run: bool = False) -> Result:
    """Publica la web de la app. «source»: la carpeta compilada o el zip que dejó la fase de compilación."""
    pages: Pages | None = cfg.pages
    if pages is None:
        raise PagesError("este atalaya.toml no tiene [pages]")
    env = dict(env if env is not None else os.environ)
    repo = target_repo(cfg)
    if not repo:
        raise PagesError("[pages] necesita un repo: «repo» en [pages] o «releases»/«code» en [repo]")
    if source.is_file():
        site = unpack(source)
    else:  # copia: el sello y el .nojekyll no se escriben en la carpeta de la app
        site = Path(tempfile.mkdtemp(prefix="atalaya-web-"))
        shutil.copytree(source, site, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
    try:
        key = env.get("ATALAYA_PUBLISH_KEY", "") if repo != cfg.code_repo else ""
        if key:  # otro repo, con su clave de despliegue: por SSH, sin token
            from . import ssh
            try:
                with ssh.deploy_key(key, env) as ssh_env:
                    return publish_site(site, repo, pages.branch, version, env=ssh_env, dry_run=dry_run,
                                        remote=ssh.remote(repo))
            except ssh.SSHError as e:
                raise PagesError(str(e)) from None
        return publish_site(site, repo, pages.branch, version, token=token_for(cfg, env), env=env, dry_run=dry_run)
    finally:
        shutil.rmtree(site, ignore_errors=True)
