"""Versión nueva de una app (al fusionar una PR):

  0. [[setup]] (la misma preparación que las comprobaciones)
  1. sube la versión (patch, o minor/major) en todos los ficheros de [[release.version]] y el número de build
  2. compila ([[release.build]], con la clave de firma que da la CI)
  3. commit «Versión X» + etiqueta vX en la rama principal
  4. Release en el repo público con los ficheros de «artifacts»
  5. [[release.after]] (p. ej. publicar la web)

Si algo falla antes del commit, los ficheros vuelven a como estaban. Si falla después (Release o web), repetirlo
no sube otra versión: el último commit lleva la marca «Atalaya-Release: vX» y se continúa desde ahí.
"""
from __future__ import annotations

import glob
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import Config, Release, Step
from .releases import PublishError, Publisher
from .runner import Report, StepResult, run_command, shell_join

TRAILER = "Atalaya-Release:"
BUMPS = ("patch", "minor", "major")

from .conventional import format_notes  # noqa: E402,F401  (las notas: misma función que el dashboard)


class VersionError(Exception):
    pass


def _regex(pattern: str) -> re.Pattern[str]:
    out = re.escape(pattern)
    out = out.replace(re.escape("{version}"), r"(?P<v>\d+(?:\.\d+)*)").replace(re.escape("{code}"), r"(?P<v>\d+)")
    return re.compile(out, re.MULTILINE)


def read_version(rel: Release, cwd: str) -> tuple[str, int | None]:
    """La versión y el número de build actuales. Todos los ficheros tienen que coincidir."""
    versions: set[str] = set()
    codes: set[int] = set()
    for vf in rel.versions:
        path = Path(cwd, vf.file)
        if not path.exists():
            raise VersionError(f"no existe {vf.file}")
        found = _regex(vf.pattern).findall(path.read_text(encoding="utf-8"))
        if len(found) != 1:
            raise VersionError(f"{vf.file}: «{vf.pattern}» aparece {len(found)} veces (tiene que ser 1)")
        if "{version}" in vf.pattern:
            versions.add(found[0])
        else:
            codes.add(int(found[0]))
    if len(versions) != 1 or len(codes) > 1:
        raise VersionError(f"las versiones no coinciden entre ficheros: {sorted(versions)} {sorted(codes)}")
    return versions.pop(), (codes.pop() if codes else None)


def bump(version: str, kind: str) -> str:
    if kind not in BUMPS:
        raise VersionError(f"subida desconocida: {kind}")
    parts = [int(p) for p in version.split(".")]
    n = len(parts)
    parts += [0] * (3 - n)
    i = BUMPS.index(kind)
    i = 2 - i  # patch → 2, minor → 1, major → 0
    parts[i] += 1
    parts[i + 1:] = [0] * (len(parts) - i - 1)
    # «1.15» sigue con dos cifras en las minor (1.16) y pasa a tres en las patch (1.15.1)
    while len(parts) > max(n, 2) and parts[-1] == 0:
        parts.pop()
    return ".".join(map(str, parts))


def write_version(rel: Release, cwd: str, version: str, code: int | None) -> list[str]:
    touched = []
    for vf in rel.versions:
        path = Path(cwd, vf.file)
        text = path.read_text(encoding="utf-8")
        value = version if "{version}" in vf.pattern else str(code)
        new = _regex(vf.pattern).sub(lambda m: m.group(0)[:m.start("v") - m.start()] + value
                                     + m.group(0)[m.end("v") - m.start():], text, count=1)
        if new != text:
            path.write_text(new, encoding="utf-8", newline="")
        if vf.file not in touched:
            touched.append(vf.file)
    return touched


def _git(cwd: str, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise VersionError(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def _tag_free_or_here(cwd: str, tag: str) -> bool:
    """La etiqueta no existe (en local ni en origin) o apunta al commit actual."""
    subprocess.run(["git", "fetch", "-q", "origin", f"refs/tags/{tag}:refs/tags/{tag}"], cwd=cwd, capture_output=True)
    out = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"], cwd=cwd,
                         capture_output=True, text=True)
    return out.returncode != 0 or out.stdout.strip() == _git(cwd, "rev-parse", "HEAD")


@dataclass
class ReleaseReport(Report):
    version: str | None = None
    previous: str | None = None
    url: str | None = None
    resumed: bool = False

    @property
    def status(self) -> str:
        return "fallo" if self.failures else ("version-publicada" if self.url else "ok")


MERGE_RE = re.compile(r"^Merge pull request #(\d+) ")


def pending_titles(rel: Release, cwd: str) -> list[str] | None:
    """Títulos de las PR fusionadas desde la última versión (la etiqueta de la versión actual), en orden.
    None si esa etiqueta no existe (primera versión, o un release a medias que hay que continuar)."""
    current, _ = read_version(rel, cwd)
    tag = rel.tag.format(version=current)
    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], cwd=cwd,
                      capture_output=True).returncode != 0:
        return None
    out = subprocess.run(["git", "log", "--merges", "--reverse", "--format=%s%x1f%b%x1e", f"{tag}..HEAD"],
                         cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    titles = []
    for entry in out.split("\x1e"):
        subject, _, body = entry.strip().partition("\x1f")
        if MERGE_RE.match(subject):
            title = next((l.strip() for l in body.splitlines() if l.strip()), "")
            if title:
                titles.append(title)
    return titles


def combined_bump(titles: list[str]) -> str:
    """La versión que toca a un grupo de cambios: la mayor de las de cada título."""
    from .conventional import bump_for
    order = ["none", "patch", "minor", "major"]
    return max((bump_for(t) for t in titles), key=order.index, default="none")


def find_apksigner() -> str | None:
    """apksigner del Android SDK (los runners de GitHub lo traen en $ANDROID_HOME/build-tools)."""
    import shutil
    if shutil.which("apksigner"):
        return shutil.which("apksigner")
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(var)
        if not root:
            continue
        tools = sorted(Path(root, "build-tools").glob("*/apksigner*"), key=lambda p: p.parent.name)
        if tools:
            return str(tools[-1])
    return None


def apk_cert_sha256(apk: Path) -> tuple[str, str]:
    """(sha256 del certificado del primer firmante, error). Error si no se puede verificar."""
    tool = find_apksigner()
    if not tool:
        return "", "no encuentro apksigner (Android SDK) para comprobar la firma"
    out = subprocess.run([tool, "verify", "--print-certs", str(apk)], capture_output=True, text=True)
    if out.returncode != 0:
        return "", "la firma no es válida: " + (out.stderr or out.stdout).strip()[-300:]
    m = re.search(r"Signer #1 certificate SHA-256 digest: ([0-9a-f]{64})", out.stdout)
    return (m.group(1), "") if m else ("", "apksigner no muestra el certificado")


def run_release(cfg: Config, cwd: str, kind: str, notes: str, publisher: Publisher, *, push: bool = True,
                env: dict | None = None, echo: bool = True) -> ReleaseReport:
    rel = cfg.release
    if rel is None:
        raise VersionError("este atalaya.toml no tiene [release]")
    rep = ReleaseReport(app_id=cfg.app_id)

    def fail(name: str, text: str) -> ReleaseReport:
        rep.results.append(StepResult("release", name, "", False, None, 0.0, output_tail=text))
        return rep

    def do(step: Step, step_env: dict) -> bool:
        for attempt in range(step.retries + 1):
            result = run_command("release", step, cwd, step_env, echo)
            if result.ok:
                break
        rep.results.append(result)
        return result.ok

    # la misma preparación que las comprobaciones (SDK, entornos…)
    for step in cfg.setup:
        if not do(step, dict(env if env is not None else os.environ)):
            return rep

    try:
        current, code = read_version(rel, cwd)
    except VersionError as e:
        return fail("versión", str(e))
    head = _git(cwd, "log", "-1", "--format=%B")
    tag_now = rel.tag.format(version=current)
    rep.resumed = f"{TRAILER} {tag_now}" in head and _tag_free_or_here(cwd, tag_now)
    if rep.resumed:
        version, new_code = current, code
        print(f"El último commit ya es la versión {current}: continúo ese release (sin subir otra versión).")
    else:
        version = bump(current, kind)
        # una etiqueta que ya existe es una versión publicada (p. ej. a mano mientras tanto): se salta
        while not _tag_free_or_here(cwd, rel.tag.format(version=version)):
            print(f"La versión {version} ya existe (etiqueta en otro commit): paso a la siguiente.")
            version = bump(version, "patch")
        new_code = code + 1 if code is not None else None
        print(f"Versión {current} -> {version}" + (f" (build {code} -> {new_code})" if code is not None else ""))
    rep.previous, rep.version = current, version
    tag = rel.tag.format(version=version)
    touched = [] if rep.resumed else write_version(rel, cwd, version, new_code)

    step_env = dict(env if env is not None else os.environ)
    step_env.update(ATALAYA_VERSION=version, ATALAYA_TAG=tag, ATALAYA_BUILD=str(new_code or ""))

    def restore() -> None:
        if touched:
            subprocess.run(["git", "checkout", "--", *touched], cwd=cwd, capture_output=True)

    for step in rel.build:
        if not do(step, step_env):
            restore()
            return rep
    files: list[Path] = []
    for pattern in rel.artifacts:
        found = sorted(Path(p) for p in glob.glob(os.path.join(cwd, pattern)))
        if not found:
            restore()
            return fail("ficheros", f"«{pattern}» no encuentra nada tras compilar")
        files += found

    if rel.apk_cert_sha256:
        for apk in (f for f in files if f.suffix.lower() == ".apk"):
            got, err = apk_cert_sha256(apk)
            if got != rel.apk_cert_sha256:
                restore()
                return fail("firma", f"{apk.name}: " + (err or f"firmado con otro certificado ({got}); se esperaba "
                                                              f"{rel.apk_cert_sha256}. No se publica: no se "
                                                              "instalaría encima de la versión anterior"))
            print(f"Firma correcta: {apk.name}")

    if not push:
        restore()
        print(f"(prueba) No se sube nada. Se publicaría {tag} con: {', '.join(f.name for f in files) or '-'}")
        return rep

    branch = cfg.default_branch
    if not rep.resumed:
        msg = rel.commit_message.format(version=version, name=cfg.name)
        script = " && ".join([
            shell_join(["git", "commit", "-q", "-m", msg, "-m", f"{TRAILER} {tag}", "--", *touched]),
            # si alguien (p. ej. los datos automáticos) ha subido algo mientras, se pone encima y se reintenta
            f"( {shell_join(['git', 'push', 'origin', f'HEAD:{branch}'])} || ( "
            f"{shell_join(['git', 'pull', '--rebase', 'origin', branch])} && "
            f"{shell_join(['git', 'push', 'origin', f'HEAD:{branch}'])} ) )",
        ])
        if not do(Step("subir la versión", script, 600), step_env):
            return rep
    tag_script = shell_join(["git", "push", "origin", tag])
    if not _git(cwd, "tag", "--list", tag):
        tag_script = shell_join(["git", "tag", "-a", tag, "-m", f"{cfg.name} {version}"]) + " && " + tag_script
    if not do(Step("etiqueta", tag_script, 300), step_env):
        return rep

    if cfg.releases_repo:
        body = format_notes(notes) or f"- {cfg.name} {version}"
        if rel.notes_footer:
            body += "\n\n" + rel.notes_footer.format(version=version, name=cfg.name)
        title = rel.title.format(version=version, name=cfg.name)
        try:
            rep.url = publisher.publish(cfg.releases_repo, tag, title, body, files)
        except PublishError as e:
            return fail("publicar la release", str(e))
        rep.results.append(StepResult("release", "publicar la release", f"Release {tag}", True, 0, 0.0))
        print(f"Publicada: {rep.url}")
    else:
        rep.url = tag

    for step in rel.after:
        do(step, step_env)
    return rep
