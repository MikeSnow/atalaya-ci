"""Adaptadores de proveedor de repositorios (issues): GitHub y GitLab."""
from __future__ import annotations

import json
import os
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
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                raw = res.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise ProviderError(f"GitHub {method} {path}: {e.code} {detail}") from None
        return json.loads(raw) if raw else None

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
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                raw = res.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise ProviderError(f"GitLab {method} {path}: {e.code} {detail}") from None
        return json.loads(raw) if raw else None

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
