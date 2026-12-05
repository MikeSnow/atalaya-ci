"""Versión nueva de una app (al fusionar una PR):

  0. [[setup]] (la misma preparación que las comprobaciones)
  1. sube la versión (patch, o minor/major) en todos los ficheros de [[release.version]] y el número de build
  2. compila ([[release.build]], con la clave de firma que da la CI)
  3. commit «Versión X» + etiqueta vX en la rama principal
  4. Release en el repo público con los ficheros de «artifacts»
  5. la web de [pages] en GitHub Pages
  6. [[release.after]] (p. ej. publicar datos)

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

from . import conventional
from .config import DEFAULT_RUNNER, Config, Release, Step
from .releases import PublishError, Publisher
from .conventional import BUMPS, format_notes  # noqa: F401  (notas y versiones: lo mismo que el dashboard)
from .runner import Report, StepResult, run_command, shell_join

TRAILER = "Atalaya-Release:"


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
    try:
        return conventional.bump(version, kind)
    except ValueError as e:
        raise VersionError(str(e)) from None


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
    web: str | None = None   # URL de la web si se ha publicado una nueva ([pages])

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


def half_done(cfg: Config, cwd: str) -> tuple[str, list[str]] | None:
    """Si el último commit es el de una versión (lleva la marca Atalaya-Release de la versión actual), su etiqueta
    y los títulos de las PR que entraron en ella (las fusionadas desde la versión anterior). None si no lo es.
    Sirve para retomar una versión que subió el commit y la etiqueta pero no llegó a publicar la Release."""
    rel = cfg.release
    if rel is None:
        return None
    current, _ = read_version(rel, cwd)
    tag = rel.tag.format(version=current)
    if f"{TRAILER} {tag}" not in _git(cwd, "log", "-1", "--format=%B"):
        return None
    prev = subprocess.run(["git", "describe", "--tags", "--abbrev=0", "HEAD^"], cwd=cwd, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    span = f"{prev.stdout.strip()}..HEAD" if prev.returncode == 0 and prev.stdout.strip() else "HEAD"
    out = subprocess.run(["git", "log", "--merges", "--reverse", "--format=%s%x1f%b%x1e", span], cwd=cwd,
                         capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    titles = []
    for entry in out.split(chr(0x1e)):
        subject, _, body = entry.strip().partition(chr(0x1f))
        if MERGE_RE.match(subject):
            title = next((line.strip() for line in body.splitlines() if line.strip()), "")
            if title:
                titles.append(title)
    return tag, titles


combined_bump = conventional.combined_bump


def find_apksigner() -> str | None:
    """apksigner del Android SDK (los runners de GitHub lo traen en $ANDROID_HOME/build-tools)."""
    import shutil
    if shutil.which("apksigner"):
        return shutil.which("apksigner")
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(var)
        if not root:
            continue
        tools = sorted((t for t in Path(root, "build-tools").glob("*/apksigner*") if t.suffix in ("", ".bat")),
                       key=lambda t: [int(n) if n.isdigit() else -1 for n in re.split(r"[.-]", t.parent.name)])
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
    text = (out.stdout or "") + "\n" + (out.stderr or "")
    # «Signer #1 certificate …» o, según la versión y el esquema de firma, «Signer (minSdkVersion=…) certificate …»
    m = re.search(r"(?i)Signer[^\n]*?certificate SHA-256 digest: ([0-9a-f]{64})", text)
    if m:
        return m.group(1), ""
    return "", f"{Path(tool).parent.name}/apksigner no muestra el certificado: " + text.strip()[-400:]


@dataclass
class Target:
    """La versión que se va a publicar."""
    current: str
    version: str
    code: int | None
    tag: str
    resumed: bool


def plan_target(cfg: Config, cwd: str, kind: str) -> Target:
    """Calcula la versión nueva (sin tocar nada). Si el último commit ya es una versión sin publicar, la continúa."""
    rel = cfg.release
    if rel is None:
        raise VersionError("este atalaya.toml no tiene [release]")
    current, code = read_version(rel, cwd)
    head = _git(cwd, "log", "-1", "--format=%B")
    tag_now = rel.tag.format(version=current)
    if f"{TRAILER} {tag_now}" in head and _tag_free_or_here(cwd, tag_now):
        print(f"El último commit ya es la versión {current}: continúo ese release (sin subir otra versión).")
        return Target(current, current, code, tag_now, True)
    version = bump(current, kind)
    # una etiqueta que ya existe es una versión publicada (p. ej. a mano mientras tanto): se salta
    while not _tag_free_or_here(cwd, rel.tag.format(version=version)):
        print(f"La versión {version} ya existe (etiqueta en otro commit): paso a la siguiente.")
        version = bump(version, "patch")
    new_code = code + 1 if code is not None else None
    print(f"Versión {current} -> {version}" + (f" (build {code} -> {new_code})" if code is not None else ""))
    return Target(current, version, new_code, rel.tag.format(version=version), False)


def step_env(step: Step, base: dict, target: Target | None = None) -> dict:
    """Entorno de un paso: la versión y SOLO los secretos que el paso declara (de ATALAYA_SECRETS, el JSON con
    los secretos del environment que pasa la CI). El JSON entero nunca llega a los comandos."""
    import json
    env = {k: v for k, v in base.items() if k != "ATALAYA_SECRETS"}
    if target is not None:
        env.update(ATALAYA_VERSION=target.version, ATALAYA_TAG=target.tag, ATALAYA_BUILD=str(target.code or ""))
    if step.secrets:
        try:
            all_secrets = json.loads(base.get("ATALAYA_SECRETS") or "{}")
        except ValueError:
            all_secrets = {}
        for name in step.secrets:
            if all_secrets.get(name):
                env[name] = all_secrets[name]
    return env


def _runner(rep: ReleaseReport, cwd: str, base: dict, target: Target | None, echo: bool):
    def do(step: Step) -> bool:
        for _ in range(step.retries + 1):
            result = run_command("release", step, cwd, step_env(step, base, target), echo)
            if result.ok:
                break
        rep.results.append(result)
        return result.ok
    return do


def _fail(rep: ReleaseReport, name: str, text: str) -> ReleaseReport:
    rep.results.append(StepResult("release", name, "", False, None, 0.0, output_tail=text))
    return rep


def build_platform(cfg: Config, cwd: str, target: Target, platform: str | None, rep: ReleaseReport, *,
                   base: dict | None = None, echo: bool = True) -> list[Path] | None:
    """Compila y comprueba lo que toca en un sistema (None = todos, en este mismo proceso) y devuelve los ficheros
    para la Release. None si algo falla (el fallo queda en rep)."""
    rel = cfg.release
    assert rel is not None
    base = dict(base if base is not None else os.environ)
    do = _runner(rep, cwd, base, target, echo)
    mine = (lambda s: True) if platform is None else (lambda s: s.platform == platform)
    for step in (s for s in cfg.setup if mine(s)):
        if not do(step):
            return None
    builds = [s for s in rel.build if mine(s)]
    for step in builds:
        if not do(step):
            return None
    patterns = [a for s in builds for a in s.artifacts]
    if platform is None or platform == DEFAULT_RUNNER:
        patterns += list(rel.artifacts)
    files: list[Path] = []
    for pattern in patterns:
        found = sorted(Path(p) for p in glob.glob(os.path.join(cwd, pattern)) if Path(p).is_file())
        if not found:
            _fail(rep, "ficheros", f"«{pattern}» no encuentra nada tras compilar")
            return None
        files += [f for f in found if f not in files]
    apks = [f for f in files if f.suffix.lower() == ".apk"]
    if rel.apk_cert_sha256 and apks:
        for apk in apks:
            got, err = apk_cert_sha256(apk)
            if got != rel.apk_cert_sha256:
                _fail(rep, "firma", f"{apk.name}: " + (err or f"firmado con otro certificado ({got}); se esperaba "
                                                           f"{rel.apk_cert_sha256}. No se publica: no se "
                                                           "instalaría encima de la versión anterior"))
                return None
            print(f"Firma correcta: {apk.name}")
        # resultado en verde: así se cierra la issue de una firma que antes falló
        rep.results.append(StepResult("release", "firma", "", True, 0, 0.0))
    for step in (s for s in rel.verify if mine(s)):
        if not do(step):
            return None
    return files


BUILD_SITE, PUBLISH_SITE = "compilar la web", "publicar la web"


def build_site(cfg: Config, cwd: str, target: Target, rep: ReleaseReport, out: Path, *, base: dict | None = None,
               echo: bool = True) -> bool:
    """[pages]: compila la web (si tiene «build») y la deja empaquetada en «out» para la fase de publicación.
    False si algo falla (queda en rep). Sin [pages] no hace nada."""
    from . import pages
    if cfg.pages is None:
        return True
    base = dict(base if base is not None else os.environ)
    if cfg.pages.build:
        if not _runner(rep, cwd, base, target, echo)(Step(BUILD_SITE, cfg.pages.build, cfg.pages.timeout)):
            return False
    try:
        folder = pages.site_dir(cfg, cwd)
    except pages.PagesError as e:
        _fail(rep, BUILD_SITE, str(e))
        return False
    pages.pack(folder, out)
    if not cfg.pages.build:  # en verde también sin comando: así se cierra la issue de una web que antes faltaba
        rep.results.append(StepResult("release", BUILD_SITE, cfg.pages.dir, True, 0, 0.0))
    return True


def checksums(files: list[Path], out_dir: Path) -> Path:
    """SHA256SUMS.txt (formato de sha256sum) con la huella de cada fichero de la Release."""
    import hashlib
    lines = []
    for f in sorted(files, key=lambda p: p.name):
        h = hashlib.sha256()
        with f.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        lines.append(f"{h.hexdigest()}  {f.name}")
    out = out_dir / "SHA256SUMS.txt"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return out


def publish_target(cfg: Config, cwd: str, target: Target, notes: str, files: list[Path], publisher: Publisher,
                   rep: ReleaseReport, touched: list[str], *, base: dict | None = None,
                   echo: bool = True, prepared: bool = False, site: Path | None = None) -> ReleaseReport:
    """Commit de la versión, etiqueta, Release (con SHA256SUMS.txt), la web de [pages] y [[release.after]].

    site: la web empaquetada por build_site (solo con [pages]).

    prepared: el [[setup]] ya se ha ejecutado en esta carpeta (todo en un proceso). En la CI la publicación corre
    en una máquina limpia: antes de [[release.after]] se prepara como en las comprobaciones (p. ej. el .venv o
    node_modules que usan esos pasos)."""
    import tempfile
    rel = cfg.release
    assert rel is not None
    base = dict(base if base is not None else os.environ)
    do = _runner(rep, cwd, base, target, echo)
    names = [f.name for f in files]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        return _fail(rep, "ficheros", "dos sistemas dejan ficheros con el mismo nombre: " + ", ".join(dup))
    branch = cfg.default_branch
    if not target.resumed:
        msg = rel.commit_message.format(version=target.version, name=cfg.name)
        script = " && ".join([
            shell_join(["git", "commit", "-q", "-m", msg, "-m", f"{TRAILER} {target.tag}", "--", *touched]),
            # si alguien (p. ej. los datos automáticos) ha subido algo mientras, se pone encima y se reintenta
            f"( {shell_join(['git', 'push', 'origin', f'HEAD:{branch}'])} || ( "
            f"{shell_join(['git', 'fetch', '-q', 'origin', branch])} && {shell_join(['git', 'rebase', 'FETCH_HEAD'])}"
            f" && {shell_join(['git', 'push', 'origin', f'HEAD:{branch}'])} ) )",
        ])
        if not do(Step("subir la versión", script, 600)):
            return rep
    # GitHub rechaza a veces («remote rejected … (failed)») una etiqueta subida justo tras el commit: se reintenta
    push = shell_join(["git", "push", "origin", target.tag])
    tag_script = f"( {push} || ( sleep 10 && {push} ) || ( sleep 30 && {push} ) )"
    if not _git(cwd, "tag", "--list", target.tag):
        tag_script = shell_join(["git", "tag", "-a", target.tag, "-m", f"{cfg.name} {target.version}"]) + " && " + tag_script
    if not do(Step("etiqueta", tag_script, 300)):
        return rep

    if cfg.releases_repo:
        body = format_notes(notes) or f"- {cfg.name} {target.version}"
        if rel.notes_footer:
            body += "\n\n" + rel.notes_footer.format(version=target.version, name=cfg.name)
        title = rel.title.format(version=target.version, name=cfg.name)
        upload = list(files)
        if files:
            upload.append(checksums(files, Path(tempfile.mkdtemp(prefix="atalaya-sums-"))))
        try:
            rep.url = publisher.publish(cfg.releases_repo, target.tag, title, body, upload)
        except PublishError as e:
            return _fail(rep, "publicar la release", str(e))
        rep.results.append(StepResult("release", "publicar la release", f"Release {target.tag}", True, 0, 0.0))
        print(f"Publicada: {rep.url}")
    else:
        rep.url = target.tag

    if cfg.pages is not None:
        from . import pages
        try:
            if site is None or not site.exists():
                raise pages.PagesError("falta la web compilada (la deja la compilación de Linux)")
            res = pages.publish(cfg, site, target.version, env=base)
        except pages.PagesError as e:
            _fail(rep, PUBLISH_SITE, str(e))
        else:
            print(res.text)
            rep.web = res.url if res.published else None
            rep.results.append(StepResult("release", PUBLISH_SITE, pages.target_repo(cfg), True, 0, 0.0))

    if rel.after and not prepared:
        for step in (s for s in cfg.setup if s.platform == DEFAULT_RUNNER):
            if not do(step):
                return rep
    for step in rel.after:
        do(step)
    return rep


def run_release(cfg: Config, cwd: str, kind: str, notes: str, publisher: Publisher, *, push: bool = True,
                env: dict | None = None, echo: bool = True) -> ReleaseReport:
    """Las tres fases seguidas en este proceso (lo de siempre, y lo que usa una app que solo compila en Linux).
    Con compilaciones en varios sistemas, la CI las reparte: release-plan → release-build (en cada sistema) →
    release-publish."""
    if cfg.release is None:
        raise VersionError("este atalaya.toml no tiene [release]")
    rep = ReleaseReport(app_id=cfg.app_id)
    try:
        target = plan_target(cfg, cwd, kind)
    except VersionError as e:
        return _fail(rep, "versión", str(e))
    rep.previous, rep.version, rep.resumed = target.current, target.version, target.resumed
    touched = [] if target.resumed else write_version(cfg.release, cwd, target.version, target.code)

    def restore() -> None:
        if touched:
            subprocess.run(["git", "checkout", "--", *touched], cwd=cwd, capture_output=True)

    files = build_platform(cfg, cwd, target, None, rep, base=env, echo=echo)
    if files is None:
        restore()
        return rep
    site = None
    if cfg.pages is not None:
        import tempfile
        from . import pages
        site = Path(tempfile.mkdtemp(prefix="atalaya-web-")) / pages.BUNDLE
        if not build_site(cfg, cwd, target, rep, site, base=env, echo=echo):
            restore()
            return rep
    if not push:
        restore()
        print(f"(prueba) No se sube nada. Se publicaría {target.tag} con: {', '.join(f.name for f in files) or '-'}"
              + (f" y la web de {cfg.pages.dir}/" if cfg.pages else ""))
        return rep
    return publish_target(cfg, cwd, target, notes, files, publisher, rep, touched, base=env, echo=echo,
                          prepared=True, site=site)
