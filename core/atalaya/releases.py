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
    def __init__(self, token: str, api: str = "https://api.github.com", uploads: str = "https://uploads.github.com"):
        self._token, self.api, self.uploads = token, api.rstrip("/"), uploads.rstrip("/")

    def _req(self, method: str, url: str, body: dict | None = None, data: bytes | None = None,
             ctype: str = "application/json") -> object:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "atalaya"}
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = ctype
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=headers),
                                        timeout=600) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            detail = e.read().decode("utf-8", "replace")[:300]
            raise PublishError(f"GitHub {method} {url.split('/repos/')[-1]}: {e.code} {detail}") from None
        except urllib.error.URLError as e:
            raise PublishError(f"GitHub {method}: {e.reason}") from None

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
            ctype = CONTENT_TYPES.get(f.suffix.lower()) or mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            url = f"{self.uploads}/repos/{repo}/releases/{rel['id']}/assets?name={urllib.parse.quote(f.name)}"
            self._req("POST", url, data=f.read_bytes(), ctype=ctype)
            print(f"  subido {f.name} ({f.stat().st_size // 1024} KB)")
        if rel.get("draft"):
            rel = self._req("PATCH", f"{base}/{rel['id']}", {"draft": False, "make_latest": "true"})
        assert isinstance(rel, dict)
        return rel["html_url"]


def from_env(dry_run: bool = False) -> Publisher:
    if dry_run:
        return DryRun()
    # Releases en otro repo (público): ATALAYA_PUBLISH_TOKEN. En el propio repo de la app basta el token de la CI.
    token = os.environ.get("ATALAYA_PUBLISH_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")
    return GitHubReleases(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
