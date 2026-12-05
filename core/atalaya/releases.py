"""Publica una Release (con sus ficheros) en el repositorio de releases.

El token es ATALAYA_PUBLISH_TOKEN: fine-grained, limitado a los repos públicos de releases. Nunca se escribe en
la salida. La Release se crea como borrador, se suben los ficheros y solo entonces se hace pública, para que
nadie (ni el actualizador de la app) vea una versión sin su APK. Si ya existía, sus ficheros se sustituyen:
así se puede repetir un release a medias.
"""
from __future__ import annotations

import json
import mimetypes
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Protocol

from .providers import RETRY_WAITS, http_json

CONTENT_TYPES = {".apk": "application/vnd.android.package-archive", ".aab": "application/octet-stream"}


class PublishError(Exception):
    pass


class Publisher(Protocol):
    def publish(self, repo: str, tag: str, title: str, notes: str, files: list[Path]) -> str: ...


class DryRun:
    def __init__(self) -> None:
        self.published: list[tuple[str, str, str, str, list[str]]] = []

    def publish(self, repo: str, tag: str, title: str, notes: str, files: list[Path]) -> str:
        self.published.append((repo, tag, title, notes, [f.name for f in files]))
        print(f"[dry-run] Release {tag} «{title}» en {repo} con {', '.join(f.name for f in files) or '(sin ficheros)'}")
        return f"https://github.com/{repo}/releases/tag/{tag}"


class GitHubReleases:
    waits = RETRY_WAITS

    def __init__(self, token: str, api: str = "https://api.github.com", uploads: str = "https://uploads.github.com"):
        self._token, self.api, self.uploads = token, api.rstrip("/"), uploads.rstrip("/")

    def _req(self, method: str, url: str, body: dict | None = None, data: bytes | None = None,
             ctype: str = "application/json") -> object:
        """JSON de la respuesta; None si es un 404. Reintenta los fallos pasajeros (providers.http_json)."""
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "atalaya"}
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = ctype
        who = f"GitHub {method} {url.split('/repos/')[-1].split('?')[0]}"
        return http_json(urllib.request.Request(url, data=data, method=method, headers=headers), who,
                         timeout=600, waits=self.waits, error=PublishError, not_found_none=True)

    def _upload(self, base: str, repo: str, rel_id: int, f: Path) -> None:
        """Sube un fichero. Si la subida se corta, GitHub puede dejar un fichero a medias con ese nombre: se borra
        y se intenta una vez más."""
        ctype = CONTENT_TYPES.get(f.suffix.lower()) or mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        url = f"{self.uploads}/repos/{repo}/releases/{rel_id}/assets?name={urllib.parse.quote(f.name)}"
        try:
            self._req("POST", url, data=f.read_bytes(), ctype=ctype)
        except PublishError as e:
            print(f"  la subida de {f.name} ha fallado ({e}): reintento", flush=True)
            rel = self._req("GET", f"{base}/{rel_id}") or {}
            for a in rel.get("assets", []):
                if a["name"] == f.name:
                    self._req("DELETE", f"{base}/assets/{a['id']}")
            self._req("POST", url, data=f.read_bytes(), ctype=ctype)
        print(f"  subido {f.name} ({f.stat().st_size // 1024} KB)")

    def publish(self, repo: str, tag: str, title: str, notes: str, files: list[Path]) -> str:
        if not self._token:
            raise PublishError("Falta ATALAYA_PUBLISH_TOKEN (token limitado al repo de releases)")
        base = f"{self.api}/repos/{repo}/releases"
        rel = self._req("GET", f"{base}/tags/{urllib.parse.quote(tag)}")
        if rel is None:  # también puede existir como borrador (los borradores no salen por etiqueta)
            for r in self._req("GET", f"{base}?per_page=30") or []:
                if r.get("tag_name") == tag:
                    rel = r
                    break
        if rel is None:
            rel = self._req("POST", base, {"tag_name": tag, "name": title, "body": notes, "draft": True})
        else:
            self._req("PATCH", f"{base}/{rel['id']}", {"name": title, "body": notes})
        assert isinstance(rel, dict)
        existing = {a["name"]: a["id"] for a in rel.get("assets", [])}
        for f in files:
            if f.name in existing:
                self._req("DELETE", f"{base}/assets/{existing[f.name]}")
            self._upload(base, repo, rel["id"], f)
        if rel.get("draft"):
            rel = self._req("PATCH", f"{base}/{rel['id']}", {"draft": False, "make_latest": "true"})
        assert isinstance(rel, dict)
        return rel["html_url"]


class PushReleases:
    """Publica en otro repo SIN token, con su clave de despliegue (ATALAYA_PUBLISH_KEY: no caduca y solo vale para
    ese repo). Sube a la rama «atalaya-publicar» los ficheros, release.json y el workflow «Atalaya publicar»
    (GitHub ejecuta el workflow del commit que se sube, no el de la rama principal): ese workflow crea la Release
    con el token del propio repo (borrador → ficheros → pública) y borra la rama. Aquí se espera a que termine
    y se comprueba que la Release ha quedado publicada."""

    BRANCH = "atalaya-publicar"
    WORKFLOW = Path(__file__).with_name("atalaya-publicar.yml")

    def __init__(self, key: str, token: str = "", api: str = "https://api.github.com", *, timeout: int = 600,
                 poll: float = 10) -> None:
        self._key, self._token, self.api, self.timeout, self.poll = key, token, api.rstrip("/"), timeout, poll

    def remote(self, repo: str) -> str:
        from . import ssh
        return ssh.remote(repo)

    def session(self):
        from . import ssh
        return ssh.deploy_key(self._key)

    def _git(self, args: list[str], cwd: str, env: dict) -> str:
        import subprocess
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", env={**env, "GIT_TERMINAL_PROMPT": "0"})
        if out.returncode != 0:
            raise PublishError(f"git {args[0]}: {(out.stderr or out.stdout).strip()[-400:]}")
        return out.stdout

    def published(self, repo: str, tag: str, names: list[str]) -> str:
        """URL de la Release si está publicada con todos sus ficheros; si no, PublishError."""
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "atalaya"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        req = urllib.request.Request(f"{self.api}/repos/{repo}/releases/tags/{urllib.parse.quote(tag)}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                rel = json.load(r)
        except (OSError, ValueError) as e:
            raise PublishError(f"no encuentro la Release {tag} en {repo} tras publicarla ({e})") from None
        missing = sorted(set(names) - {a["name"] for a in rel.get("assets", [])})
        if rel.get("draft") or missing:
            raise PublishError(f"la Release {tag} de {repo} ha quedado a medias"
                               + (f": faltan {', '.join(missing)}" if missing else " (borrador)"))
        return rel["html_url"]

    def publish(self, repo: str, tag: str, title: str, notes: str, files: list[Path]) -> str:
        import shutil
        import tempfile
        import time
        from . import ssh
        names = [f.name for f in files]
        stage = Path(tempfile.mkdtemp(prefix="atalaya-publicar-"))
        try:
            (stage / "ficheros").mkdir()
            for f in files:
                shutil.copy2(f, stage / "ficheros" / f.name)
            workflows = stage / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / self.WORKFLOW.name).write_bytes(self.WORKFLOW.read_bytes().replace(b"\r\n", b"\n"))
            (stage / "release.json").write_text(json.dumps(
                {"tag": tag, "title": title, "notes": notes, "files": names}, ensure_ascii=False, indent=1),
                encoding="utf-8")
            try:
                with self.session() as env:
                    remote = self.remote(repo)
                    self._git(["init", "-q", "-b", self.BRANCH], str(stage), env)
                    self._git(["add", "-A", "-f"], str(stage), env)
                    self._git(["-c", "user.name=atalaya[bot]",
                               "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                               "commit", "-q", "-m", f"chore(release): {tag}"], str(stage), env)
                    self._git(["push", "-q", "-f", remote, f"HEAD:refs/heads/{self.BRANCH}"], str(stage), env)
                    print(f"  {len(names)} ficheros subidos a {repo} ({self.BRANCH}): esperando a que publique {tag}")
                    deadline = time.monotonic() + self.timeout
                    while self._git(["ls-remote", "--heads", remote, f"refs/heads/{self.BRANCH}"], str(stage), env).strip():
                        if time.monotonic() > deadline:
                            raise PublishError(
                                f"{repo} no ha publicado {tag} en {self.timeout // 60} min: mira el workflow «Atalaya "
                                f"publicar» en https://github.com/{repo}/actions (¿Actions desactivado en ese repo?)")
                        time.sleep(self.poll)
            except ssh.SSHError as e:
                raise PublishError(str(e)) from None
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        return self.published(repo, tag, names)


class Auto:
    """Elige cómo publicar según dónde: en el propio repo de la app, el token de la CI; en otro, la clave de
    despliegue si la hay (ATALAYA_PUBLISH_KEY) y, si no, el token de publicación (ATALAYA_PUBLISH_TOKEN)."""

    def __init__(self, env: dict) -> None:
        self.env = env

    def pick(self, repo: str) -> Publisher:
        env = self.env
        api = env.get("GITHUB_API_URL", "https://api.github.com")
        own = repo.lower() == env.get("GITHUB_REPOSITORY", "").lower()
        if env.get("ATALAYA_PUBLISH_KEY") and not own:
            return PushReleases(env["ATALAYA_PUBLISH_KEY"], env.get("GITHUB_TOKEN", ""), api)
        token = env.get("GITHUB_TOKEN", "") if own else ""
        return GitHubReleases(token or env.get("ATALAYA_PUBLISH_TOKEN", "") or env.get("GITHUB_TOKEN", ""), api)

    def publish(self, repo: str, tag: str, title: str, notes: str, files: list[Path]) -> str:
        return self.pick(repo).publish(repo, tag, title, notes, files)


def is_published(repo: str, tag: str, env: dict) -> bool | None:
    """¿Está publicada (y no en borrador) la Release de esa etiqueta? None si no se puede saber."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "atalaya"}
    token = env.get("GITHUB_TOKEN") or env.get("ATALAYA_PUBLISH_TOKEN") or ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    api = env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    req = urllib.request.Request(f"{api}/repos/{repo}/releases/tags/{urllib.parse.quote(tag)}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return not json.load(r).get("draft")
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except (OSError, ValueError):
        return None


def from_env(dry_run: bool = False) -> Publisher:
    if dry_run:
        return DryRun()
    return Auto(dict(os.environ))
