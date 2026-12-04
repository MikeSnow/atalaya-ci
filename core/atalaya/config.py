"""Lee y valida el atalaya.toml de una aplicación."""
from __future__ import annotations

import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROVIDERS = ("github", "gitlab", "none")
DEFAULT_TIMEOUT = 30 * 60


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Step:
    name: str
    run: str
    timeout: int = DEFAULT_TIMEOUT
    retries: int = 0          # reintentos si falla (para pasos que dependen de la red)
    # Solo en [[setup]] y [[release.*]]: dónde corre (ubuntu-latest por defecto, o windows-latest),
    # qué ficheros deja para la Release y qué secretos del environment «release» recibe como variables.
    runs_on: str = ""
    artifacts: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    shell: str = ""            # "" = el del sistema (bash en Linux; en Windows, bash de Git) · "pwsh" · "cmd"

    @property
    def platform(self) -> str:
        return self.runs_on or DEFAULT_RUNNER


DEFAULT_RUNNER = "ubuntu-latest"
# macOS no: en repos privados cada minuto cuenta como 10 (Windows, como 2)
RUNNER_RE = re.compile(r"^(ubuntu|windows)-[a-z0-9.-]+$")
SHELLS = ("", "bash", "pwsh", "cmd")


@dataclass(frozen=True)
class Data:
    """Datos que se actualizan solos: si cambian y todo pasa, se publican sin intervención."""

    update: str
    paths: tuple[str, ...]
    verify: str | None = None
    publish: str | None = None
    commit: bool = True
    commit_message: str = "data: actualización automática"
    timeout: int = DEFAULT_TIMEOUT
    # "changed": publicar solo cuando cambian. "always": ejecutar «publish» en cada pasada buena (el comando debe
    # ser idempotente y escribir una línea «atalaya: publicado» cuando de verdad publique algo). Así, si una
    # publicación falla tras el commit, la siguiente pasada la reintenta.
    publish_when: str = "changed"


@dataclass(frozen=True)
class Agent:
    enabled: bool = True
    label: str = "agente"
    max_runs_per_day: int = 3
    forbidden_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class VersionFile:
    """Dónde vive la versión. «pattern» es el texto literal con {version} y, si existe, {code} (número de build)."""

    file: str
    pattern: str


@dataclass(frozen=True)
class Release:
    """Versión nueva al fusionar una PR: sube la versión, compila (firmado), etiqueta y publica la Release."""

    versions: tuple[VersionFile, ...]
    build: tuple[Step, ...] = ()
    artifacts: tuple[str, ...] = ()
    after: tuple[Step, ...] = ()      # tras publicar la Release (p. ej. la web)
    title: str = "{name} {version}"
    tag: str = "v{version}"
    notes_footer: str = ""
    commit_message: str = "chore(release): {version}"
    # SHA-256 del certificado con el que DEBEN ir firmados los .apk (si no coincide, no se publica nada)
    apk_cert_sha256: str = ""
    # auto: cada PR fusionada publica versión · manual: se acumulan y se publican juntas con «Publicar»
    mode: str = "auto"
    verify: tuple[Step, ...] = ()     # comprobaciones de lo compilado antes de publicar (p. ej. la firma del .exe)

    @property
    def platforms(self) -> list[str]:
        """Sistemas donde hay que compilar o comprobar algo (al menos Linux, donde se publica)."""
        found = {s.platform for s in (*self.build, *self.verify)}
        return sorted(found or {DEFAULT_RUNNER})


@dataclass(frozen=True)
class Audit:
    """Comprobaciones comunes a todas las apps (core/atalaya/audit.py). Sin [audit], van con estos valores."""

    # gravedad mínima (CVSS) de una vulnerabilidad en las dependencias para que sea un fallo: low, medium, high,
    # critical; "off" no las mira
    vulnerabilities: str = "high"
    ignore: tuple[str, ...] = ()   # ids (GHSA-…, CVE-…, RUSTSEC-…) que se aceptan y no cuentan


AUDIT_LEVELS = ("off", "low", "medium", "high", "critical")


@dataclass(frozen=True)
class Pages:
    """La web de la app en GitHub Pages: se publica con cada versión (rama de una sola versión, sin historial)."""

    dir: str                      # carpeta con la web compilada (con su index.html)
    build: str | None = None      # cómo se compila, si no lo hace ya [[release.build]]
    repo: str | None = None       # por defecto, el de releases (y si no hay, el de código)
    branch: str = "gh-pages"
    timeout: int = DEFAULT_TIMEOUT


@dataclass(frozen=True)
class Config:
    app_id: str
    name: str
    provider: str
    code_repo: str
    releases_repo: str | None
    default_branch: str
    setup: tuple[Step, ...]
    checks: tuple[Step, ...]
    data: Data | None
    agent: Agent
    telegram: bool
    release: Release | None = None
    pages: Pages | None = None
    audit: Audit = Audit()
    raw: dict[str, Any] = field(repr=False, compare=False, default_factory=dict)


# --- helpers ---------------------------------------------------------------------------------------

def _table(doc: dict, key: str, where: str = "") -> dict:
    value = doc.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{where}{key}] tiene que ser una tabla")
    return value


def _check_keys(table: dict, allowed: set[str], where: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"[{where}] claves desconocidas: {', '.join(unknown)} (¿errata?)")


def _str(table: dict, key: str, where: str, *, required: bool = True, default: str | None = None) -> str | None:
    value = table.get(key, default)
    if value is None:
        if required:
            raise ConfigError(f"[{where}] falta «{key}»")
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise ConfigError(f"[{where}] «{key}» tiene que ser un texto no vacío")
    return value


def _int(table: dict, key: str, where: str, default: int) -> int:
    value = table.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"[{where}] «{key}» tiene que ser un entero positivo")
    return value


def _bool(table: dict, key: str, where: str, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"[{where}] «{key}» tiene que ser true o false")
    return value


def _str_list(table: dict, key: str, where: str, *, required: bool = False) -> tuple[str, ...]:
    value = table.get(key)
    if value is None:
        if required:
            raise ConfigError(f"[{where}] falta «{key}»")
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"[{where}] «{key}» tiene que ser una lista de textos")
    if required and not value:
        raise ConfigError(f"[{where}] «{key}» no puede estar vacía")
    return tuple(value)


def _versions(rel: dict) -> tuple[VersionFile, ...]:
    value = rel.get("version", [])
    if not isinstance(value, list) or not value:
        raise ConfigError("[release] necesita al menos un [[release.version]] (fichero y patrón de la versión)")
    out = []
    for i, item in enumerate(value, 1):
        where = f"release.version #{i}"
        if not isinstance(item, dict):
            raise ConfigError(f"[{where}] tiene que ser una tabla")
        _check_keys(item, {"file", "pattern"}, where)
        pattern = _str(item, "pattern", where)
        if pattern.count("{version}") + pattern.count("{code}") != 1:
            raise ConfigError(f"[{where}] «pattern» tiene que llevar exactamente uno de {{version}} o {{code}}")
        out.append(VersionFile(_str(item, "file", where), pattern))
    if not any("{version}" in v.pattern for v in out):
        raise ConfigError("[release] ningún [[release.version]] lleva {version}")
    return tuple(out)


def _steps(doc: dict, key: str, *, platform_keys: bool = False, release_keys: bool = False) -> tuple[Step, ...]:
    """platform_keys: admite «runs-on» y «shell» · release_keys: además «artifacts» y «secrets»."""
    value = doc.get(key, [])
    if not isinstance(value, list):
        raise ConfigError(f"[[{key}]] tiene que ser una lista de pasos")
    allowed = {"name", "run", "timeout", "retries"}
    if platform_keys or release_keys:
        allowed |= {"runs-on", "shell"}
    if release_keys:
        allowed |= {"artifacts", "secrets"}
    steps: list[Step] = []
    seen: set[str] = set()
    for i, item in enumerate(value, 1):
        where = f"{key} #{i}"
        if not isinstance(item, dict):
            raise ConfigError(f"[{where}] tiene que ser una tabla")
        _check_keys(item, allowed, where)
        name = _str(item, "name", where)
        if name in seen:
            raise ConfigError(f"[{where}] nombre repetido: «{name}»")
        seen.add(name)
        retries = item.get("retries", 0)
        if not isinstance(retries, int) or isinstance(retries, bool) or not 0 <= retries <= 5:
            raise ConfigError(f"[{where}] «retries» tiene que ser un entero entre 0 y 5")
        runs_on = _str(item, "runs-on", where, required=False, default="") or ""
        if runs_on and not RUNNER_RE.match(runs_on):
            raise ConfigError(f"[{where}] «runs-on»: ubuntu-… o windows-… (p. ej. windows-latest). macOS no: en "
                              "repos privados cada minuto cuenta como 10")
        shell = _str(item, "shell", where, required=False, default="") or ""
        if shell not in SHELLS:
            raise ConfigError(f"[{where}] «shell»: bash, pwsh o cmd")
        secrets = _str_list(item, "secrets", where)
        bad = [s for s in secrets if not re.fullmatch(r"[A-Z][A-Z0-9_]*", s)]
        if bad:
            raise ConfigError(f"[{where}] «secrets»: nombres de secretos en MAYÚSCULAS (no {', '.join(bad)})")
        steps.append(Step(name=name, run=_str(item, "run", where),
                          timeout=_int(item, "timeout", where, DEFAULT_TIMEOUT), retries=retries,
                          runs_on=runs_on, artifacts=_str_list(item, "artifacts", where), secrets=secrets,
                          shell=shell))
    return tuple(steps)


# --- API -------------------------------------------------------------------------------------------

def parse(doc: dict[str, Any]) -> Config:
    _check_keys(doc, {"app", "repo", "setup", "checks", "data", "agent", "notify", "release", "pages", "audit"}, "raíz")

    app = _table(doc, "app")
    _check_keys(app, {"id", "name", "description"}, "app")
    app_id = _str(app, "id", "app")
    if not all(c.isalnum() or c in "-_" for c in app_id):
        raise ConfigError("[app] «id» solo admite letras, números, «-» y «_»")

    repo = _table(doc, "repo")
    _check_keys(repo, {"provider", "code", "releases", "default_branch"}, "repo")
    provider = _str(repo, "provider", "repo", default="github")
    if provider not in PROVIDERS:
        raise ConfigError(f"[repo] «provider» tiene que ser uno de: {', '.join(PROVIDERS)}")

    data = None
    if "data" in doc:
        d = _table(doc, "data")
        _check_keys(d, {"update", "verify", "publish", "paths", "commit", "commit_message", "timeout",
                        "publish_when"}, "data")
        publish_when = _str(d, "publish_when", "data", default="changed")
        if publish_when not in ("changed", "always"):
            raise ConfigError("[data] «publish_when» tiene que ser \"changed\" o \"always\"")
        data = Data(
            update=_str(d, "update", "data"),
            paths=_str_list(d, "paths", "data", required=True),
            verify=_str(d, "verify", "data", required=False),
            publish=_str(d, "publish", "data", required=False),
            commit=_bool(d, "commit", "data", True),
            commit_message=_str(d, "commit_message", "data", default=Data.commit_message),
            timeout=_int(d, "timeout", "data", DEFAULT_TIMEOUT),
            publish_when=publish_when,
        )

    a = _table(doc, "agent")
    _check_keys(a, {"enabled", "label", "max_runs_per_day", "forbidden_paths"}, "agent")
    agent = Agent(
        enabled=_bool(a, "enabled", "agent", True),
        label=_str(a, "label", "agent", default="agente"),
        max_runs_per_day=_int(a, "max_runs_per_day", "agent", 3),
        forbidden_paths=_str_list(a, "forbidden_paths", "agent"),
    )

    n = _table(doc, "notify")
    _check_keys(n, {"telegram"}, "notify")

    release = None
    if "release" in doc:
        r = _table(doc, "release")
        _check_keys(r, {"version", "build", "verify", "artifacts", "after", "title", "tag", "notes_footer",
                        "commit_message", "apk_cert_sha256", "mode"}, "release")
        mode = _str(r, "mode", "release", required=False, default="auto") or "auto"
        if mode not in ("auto", "manual"):
            raise ConfigError("[release] mode: «auto» (cada PR publica) o «manual» (se publica con el botón)")
        cert = (_str(r, "apk_cert_sha256", "release", required=False, default="") or "").lower().replace(":", "")
        if cert and not re.fullmatch(r"[0-9a-f]{64}", cert):
            raise ConfigError("[release] apk_cert_sha256: 64 caracteres hexadecimales (SHA-256 del certificado)")
        release = Release(
            versions=_versions(r),
            build=_steps(r, "build", release_keys=True),
            verify=_steps(r, "verify", platform_keys=True),
            artifacts=_str_list(r, "artifacts", "release"),
            after=_steps(r, "after", release_keys=True),
            title=_str(r, "title", "release", default=Release.title),
            tag=_str(r, "tag", "release", default=Release.tag),
            notes_footer=_str(r, "notes_footer", "release", required=False, default="") or "",
            commit_message=_str(r, "commit_message", "release", default=Release.commit_message),
            apk_cert_sha256=cert,
            mode=mode,
        )
        if release.artifacts and not release.build:
            raise ConfigError("[release] tiene «artifacts» pero ningún [[release.build]] que los genere")
    au = _table(doc, "audit")
    _check_keys(au, {"vulnerabilities", "ignore"}, "audit")
    level = au.get("vulnerabilities", Audit.vulnerabilities)
    level = {True: Audit.vulnerabilities, False: "off"}.get(level, level) if isinstance(level, bool) else level
    if level not in AUDIT_LEVELS:
        raise ConfigError("[audit] «vulnerabilities»: " + ", ".join(AUDIT_LEVELS) + " (o true / false)")
    audit = Audit(vulnerabilities=level, ignore=_str_list(au, "ignore", "audit"))

    pages = None
    if "pages" in doc:
        g = _table(doc, "pages")
        _check_keys(g, {"dir", "build", "repo", "branch", "timeout"}, "pages")
        folder = _str(g, "dir", "pages").strip().replace("\\", "/")
        # una subcarpeta: publicar la raíz del repo sacaría el código a la web
        if folder.startswith("/") or ":" in folder or ".." in folder.split("/") or not folder.strip("/. "):
            raise ConfigError("[pages] «dir»: una carpeta dentro del repo, p. ej. \"dist\"")
        folder = posixpath.normpath(folder)
        branch = _str(g, "branch", "pages", default=Pages.branch)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch):
            raise ConfigError("[pages] «branch» no es un nombre de rama válido")
        pages_repo = _str(g, "repo", "pages", required=False)
        code = _str(repo, "code", "repo", required=False, default="") or ""
        target = pages_repo or _str(repo, "releases", "repo", required=False) or code
        default_branch = _str(repo, "default_branch", "repo", default="main")
        if target == code and branch == default_branch:
            # la rama de la web se sustituye entera en cada publicación: nunca puede ser la del código
            raise ConfigError(f"[pages] «branch» no puede ser la rama principal del código ({default_branch})")
        pages = Pages(dir=folder, build=_str(g, "build", "pages", required=False), repo=pages_repo, branch=branch,
                      timeout=_int(g, "timeout", "pages", DEFAULT_TIMEOUT))

    return Config(
        app_id=app_id,
        name=_str(app, "name", "app", default=app_id),
        provider=provider,
        code_repo=_str(repo, "code", "repo", required=provider != "none", default="") or "",
        releases_repo=_str(repo, "releases", "repo", required=False),
        default_branch=_str(repo, "default_branch", "repo", default="main"),
        setup=_steps(doc, "setup", platform_keys=True),
        checks=_steps(doc, "checks"),
        data=data,
        agent=agent,
        telegram=_bool(n, "telegram", "notify", True),
        release=release,
        pages=pages,
        audit=audit,
        raw=doc,
    )


def load(path: str | Path) -> Config:
    path = Path(path)
    try:
        with path.open("rb") as fh:
            doc = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"No existe {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: TOML no válido: {e}") from None
    return parse(doc)
