"""Adaptadores de proveedor de repositorios (issues): GitHub y GitLab."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Protocol


@dataclass
class Issue:
    number: int
    title: str
    body: str
    url: str


class Provider(Protocol):
    name: str

    def run_url(self) -> str | None: ...
    def list_open_issues(self, label: str) -> list[Issue]: ...
    def ensure_label(self, name: str, color: str, description: str) -> None: ...
    def create_issue(self, title: str, body: str, labels: list[str]) -> Issue: ...
    def comment(self, number: int, body: str) -> None: ...
    def close_issue(self, number: int) -> None: ...


class ProviderError(Exception):
    pass


RETRY_WAITS = (5, 20)  # segundos antes de cada reintento


def _retry_after(e: urllib.error.HTTPError) -> float | None:
    """Segundos que pide esperar el servidor (429, o 403 por límite secundario), o None si no se reintenta."""
    if e.code >= 500:
        return 0.0
    value = e.headers.get("retry-after") if e.headers else None
    if e.code == 429 or (e.code == 403 and value):
        try:
            return float(value or 0)
        except ValueError:
            return 0.0
    return None


def http_json(req: urllib.request.Request, who: str, *, timeout: float = 30, waits: tuple[float, ...] = RETRY_WAITS,
              error: type[Exception] = ProviderError, not_found_none: bool = False) -> object:
    """Hace la petición y devuelve el JSON. Reintenta ante 429 y 403 con retry-after (el servidor no ha hecho
    nada) y, si la petición no es un POST, también ante 5xx y errores de red: un POST repetido podría crear
    dos issues. Cualquier otro fallo sale como «error» (nunca un traceback de urllib)."""
    safe = req.get_method() != "POST"
    for attempt in range(len(waits) + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = res.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 404 and not_found_none:
                return None
            extra = _retry_after(e)
            if e.code >= 500 and not safe:
                extra = None
            detail = e.read().decode("utf-8", "replace")[:300]
            if extra is None or attempt == len(waits):
                raise error(f"{who}: {e.code} {detail}") from None
            wait = max(waits[attempt], min(extra, 120))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt == len(waits) or not safe:
                reason = getattr(e, "reason", None) or e
                raise error(f"{who}: sin conexión ({reason})") from None
            wait = waits[attempt]
        print(f"[atalaya] {who}: reintento {attempt + 1} de {len(waits)} en {wait:.0f}s", flush=True)
        time.sleep(wait)
    raise AssertionError("inalcanzable")


class DryRun:
    """No toca nada: escribe lo que haría. Para probar en local."""

    name = "dry-run"

    def __init__(self) -> None:
        self.created: list[Issue] = []
        self.comments: list[tuple[int, str]] = []
        self.closed: list[int] = []

    def run_url(self) -> str | None:
        return None

    def list_open_issues(self, label: str) -> list[Issue]:
        return []

    def ensure_label(self, name: str, color: str, description: str) -> None:
        pass

    def create_issue(self, title: str, body: str, labels: list[str]) -> Issue:
        issue = Issue(1000 + len(self.created), title, body, "(dry-run)")
        self.created.append(issue)
        print(f"[dry-run] crearía issue «{title}» con etiquetas {labels}")
        return issue

    def comment(self, number: int, body: str) -> None:
        self.comments.append((number, body))
        print(f"[dry-run] comentaría en #{number}")

    def close_issue(self, number: int) -> None:
        self.closed.append(number)
        print(f"[dry-run] cerraría #{number}")


class GitHub:
    name = "github"
    waits = RETRY_WAITS

    def __init__(self, repo: str, token: str, api: str = "https://api.github.com") -> None:
        if not repo or "/" not in repo:
            raise ProviderError(f"Repositorio de GitHub no válido: «{repo}»")
        if not token:
            raise ProviderError("Falta GITHUB_TOKEN")
        self.repo = repo
        self._token = token
        self._api = api.rstrip("/")

    def _req(self, method: str, path: str, body: dict | None = None) -> object:
        req = urllib.request.Request(
            f"{self._api}{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "atalaya",
                "Content-Type": "application/json",
            },
        )
        return http_json(req, f"GitHub {method} {path}", waits=self.waits)

    def run_url(self) -> str | None:
        server, repo, run = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
        return f"{server}/{repo}/actions/runs/{run}" if server and repo and run else None

    def list_open_issues(self, label: str) -> list[Issue]:
        issues: list[Issue] = []
        q = urllib.parse.quote(label)
        for page in range(1, 6):
            batch = self._req("GET", f"/repos/{self.repo}/issues?state=open&labels={q}&per_page=100&page={page}")
            assert isinstance(batch, list)
            for it in batch:
                if "pull_request" in it:
                    continue
                issues.append(Issue(it["number"], it["title"], it.get("body") or "", it["html_url"]))
            if len(batch) < 100:
                break
        return issues

    def ensure_label(self, name: str, color: str, description: str) -> None:
        try:
            self._req("POST", f"/repos/{self.repo}/labels", {"name": name, "color": color, "description": description})
        except ProviderError as e:
            if " 422 " not in str(e):  # 422 = ya existe
                raise

    def create_issue(self, title: str, body: str, labels: list[str]) -> Issue:
        it = self._req("POST", f"/repos/{self.repo}/issues", {"title": title, "body": body, "labels": labels})
        assert isinstance(it, dict)
        return Issue(it["number"], it["title"], it.get("body") or "", it["html_url"])

    def comment(self, number: int, body: str) -> None:
        self._req("POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": body})

    def close_issue(self, number: int) -> None:
        self._req("PATCH", f"/repos/{self.repo}/issues/{number}", {"state": "closed", "state_reason": "completed"})


class GitLab:
    """API v4 de GitLab (también autoalojado). Proyecto = CI_PROJECT_ID o la ruta «grupo/proyecto».
    Token: ATALAYA_GITLAB_TOKEN (token de proyecto con api, rol Reporter o más). CI_JOB_TOKEN no vale: no crea issues."""

    name = "gitlab"
    waits = RETRY_WAITS

    def __init__(self, project: str, token: str, api: str) -> None:
        if not project:
            raise ProviderError("Falta el proyecto de GitLab (repo.code o CI_PROJECT_ID)")
        if not token:
            raise ProviderError("Falta ATALAYA_GITLAB_TOKEN")
        self.project = urllib.parse.quote(project, safe="")
        self._token = token
        self._api = api.rstrip("/")

    def _req(self, method: str, path: str, body: dict | None = None) -> object:
        req = urllib.request.Request(
            f"{self._api}/projects/{self.project}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"PRIVATE-TOKEN": self._token, "Content-Type": "application/json", "User-Agent": "atalaya"})
        return http_json(req, f"GitLab {method} {path}", waits=self.waits)

    def run_url(self) -> str | None:
        return os.environ.get("CI_JOB_URL") or os.environ.get("CI_PIPELINE_URL")

    def list_open_issues(self, label: str) -> list[Issue]:
        issues: list[Issue] = []
        q = urllib.parse.quote(label)
        for page in range(1, 6):
            batch = self._req("GET", f"/issues?state=opened&labels={q}&per_page=100&page={page}")
            assert isinstance(batch, list)
            issues += [Issue(it["iid"], it["title"], it.get("description") or "", it["web_url"]) for it in batch]
            if len(batch) < 100:
                break
        return issues

    def ensure_label(self, name: str, color: str, description: str) -> None:
        try:
            self._req("POST", "/labels", {"name": name, "color": f"#{color}", "description": description})
        except ProviderError as e:
            if " 409 " not in str(e):  # 409 = ya existe
                raise

    def create_issue(self, title: str, body: str, labels: list[str]) -> Issue:
        it = self._req("POST", "/issues", {"title": title, "description": body, "labels": ",".join(labels)})
        assert isinstance(it, dict)
        return Issue(it["iid"], it["title"], it.get("description") or "", it["web_url"])

    def comment(self, number: int, body: str) -> None:
        self._req("POST", f"/issues/{number}/notes", {"body": body})

    def close_issue(self, number: int) -> None:
        self._req("PUT", f"/issues/{number}", {"state_event": "close"})


def make_provider(provider: str, repo: str, *, dry_run: bool = False) -> Provider:
    if dry_run or provider == "none":
        return DryRun()
    if provider == "github":
        return GitHub(
            repo or os.environ.get("GITHUB_REPOSITORY", ""),
            os.environ.get("GITHUB_TOKEN", ""),
            os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        )
    if provider == "gitlab":
        return GitLab(
            repo or os.environ.get("CI_PROJECT_ID", ""),
            os.environ.get("ATALAYA_GITLAB_TOKEN", ""),
            os.environ.get("CI_API_V4_URL", "https://gitlab.com/api/v4"),
        )
    raise ProviderError(f"Proveedor desconocido: {provider}")
