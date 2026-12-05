"""Línea de órdenes:

    python -m atalaya validate [--config atalaya.toml]
    python -m atalaya check    [--config atalaya.toml] [--publish] [--audit] [--dry-run] [--no-issues]
                               [--report r.json]
    python -m atalaya release  [--config atalaya.toml] [--bump auto|patch|minor|major] [--dry-run]
                               (notas/título en ATALAYA_RELEASE_NOTES; etiquetas en ATALAYA_PR_LABELS)
    python -m atalaya pages    [--config atalaya.toml] [--dry-run] [--no-build]   (la web de [pages], a mano)
    python -m atalaya pr       [--title "fix: …"] [--labels a,b]   (o ATALAYA_PR_TITLE / ATALAYA_PR_LABELS)
    python -m atalaya notify   "texto"
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import (__version__, audit, config, conventional, issues, notify, pages, providers, release, releases, runner,
               tokens)


def _summary(cfg: config.Config, rep: runner.Report, sync: issues.SyncResult | None) -> str:
    icon = {"ok": "✅", "datos-publicados": "🔄", "datos-cambiados": "📝", "fallo": "❌",
            "version-publicada": "🚀"}.get(rep.status, "·")
    lines = [f"## {icon} Atalaya · {cfg.name}: {rep.status}", "", "| Paso | Resultado | Tiempo |", "|---|---|---|"]
    for r in rep.results:
        res = "OK" if r.ok else ("tiempo agotado" if r.timed_out else f"fallo ({r.exit_code})")
        lines.append(f"| {r.label} | {res} | {r.seconds}s |")
    if sync:
        if sync.opened:
            lines.append("\nIssues nuevas: " + ", ".join(f"[#{i.number}]({i.url})" for i in sync.opened))
        if sync.closed:
            lines.append("\nIssues cerradas: " + ", ".join(f"#{n}" for n in sync.closed))
    return "\n".join(lines) + "\n"


def _step_summary(text: str) -> None:
    """Añade el texto al resumen de la ejecución de GitHub Actions (si lo hay)."""
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text)


def cmd_validate(args: argparse.Namespace) -> int:
    cfg = config.load(args.config)
    print(f"{args.config}: válido · app «{cfg.app_id}» ({cfg.name}) en {cfg.provider}:{cfg.code_repo or '-'}")
    print(f"  preparación: {len(cfg.setup)} · pruebas: {len(cfg.checks)} · datos: {'sí' if cfg.data else 'no'}"
          f" · agente: {'sí' if cfg.agent.enabled else 'no'} · vulnerabilidades: {cfg.audit.vulnerabilities}")
    if cfg.pages:
        print(f"  web: {cfg.pages.dir}/ → {pages.site_url(pages.target_repo(cfg))} (rama {cfg.pages.branch})")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    rep = runner.run_all(cfg, cwd, publish=args.publish)
    # comprobaciones comunes (vulnerabilidades): después de lo propio de la app, y solo si se ha podido preparar
    if args.audit and not any(r.kind == "setup" and not r.ok for r in rep.results):
        result = audit.run(cfg, cwd)
        if result is not None:
            rep.results.append(result)

    sync = None
    if not args.no_issues:
        provider = providers.make_provider(cfg.provider, cfg.code_repo, dry_run=args.dry_run)
        notifier = notify.Null() if args.dry_run else notify.from_env(cfg.telegram)
        try:
            sync = issues.sync(cfg, rep, provider, notifier, prune=True)
        except providers.ProviderError as e:
            print(f"[atalaya] No se han podido actualizar las issues: {e}", file=sys.stderr)
            notifier.send(f"⚠️ {cfg.name}: Atalaya no ha podido abrir/cerrar issues ({e})"[:500])
            return 2

    text = _summary(cfg, rep, sync)
    if not args.dry_run and not args.no_issues:  # solo la comprobación de main (la de las PR no tiene secretos)
        for line in tokens.check({"ATALAYA_PUBLISH_TOKEN": os.environ.get("ATALAYA_PUBLISH_TOKEN", "")},
                                 cfg.name, notify.from_env(cfg.telegram)):
            print(f"::warning::{line}")
            text += f"\n{line}\n"
    print("\n" + text)
    _step_summary(text)
    if args.report:
        Path(args.report).write_text(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if rep.failures else 0


def _kind_and_notes(cfg: config.Config, cwd: str, bump: str) -> tuple[str | None, str]:
    """Tipo de versión y notas. (None, …) si no toca publicar."""
    notes = os.environ.get("ATALAYA_RELEASE_NOTES", "")
    kind = bump
    if not notes.strip() and cfg.release:
        # «Publicar» (lanzado a mano, sin notas): una versión con todo lo fusionado desde la anterior
        titles = release.pending_titles(cfg.release, cwd)
        if titles is not None:  # None: primera versión o continuar una a medias (lo decide plan_target)
            if not titles:
                # ¿la última versión subió el commit y la etiqueta pero se quedó sin Release? Se retoma esa
                half = release.half_done(cfg, cwd)
                if half and cfg.releases_repo and \
                        releases.is_published(cfg.releases_repo, half[0], os.environ) is False:
                    print(f"La versión {half[0]} se quedó a medias (commit y etiqueta, sin Release): se continúa.")
                    return ("patch" if kind == "auto" else kind), "\n".join(half[1])
                print("No hay cambios fusionados desde la última versión: nada que publicar.")
                return None, ""
            notes = "\n".join(titles)
            print(f"Cambios desde la última versión ({len(titles)}):\n" + "\n".join(f"  - {t}" for t in titles))
            if kind == "auto":
                kind = release.combined_bump(titles)
                print(f"Versión según los cambios: {conventional.LABEL[kind]}")
                if kind == "none":
                    print("Solo hay mantenimiento: no se publica versión (elige patch para forzarla).")
                    return None, notes
    if kind == "auto":
        labels = [l for l in os.environ.get("ATALAYA_PR_LABELS", "").split(",") if l]
        kind = conventional.bump_for(notes.splitlines()[0] if notes else "", labels)
        print(f"Versión según la PR: {conventional.LABEL[kind]}")
        if kind == "none":
            print("No se publica versión.")
            return None, notes
    return kind, notes


def _finish_release(cfg: config.Config, rep: release.ReleaseReport, dry_run: bool) -> int:
    """Issues (abre si falla, cierra si sale), aviso por Telegram y resumen."""
    sync = None
    if not dry_run:
        provider = providers.make_provider(cfg.provider, cfg.code_repo)
        notifier = notify.from_env(cfg.telegram)
        try:
            sync = issues.sync(cfg, rep, provider, notifier)
        except providers.ProviderError as e:
            print(f"[atalaya] No se han podido actualizar las issues: {e}", file=sys.stderr)
        if rep.url and not rep.failures:
            notifier.send(f"🚀 {cfg.name} {rep.version} publicada\n{rep.url}"
                          + (f"\nWeb: {rep.web}" if rep.web else ""))
    text = _summary(cfg, rep, sync)
    if rep.version:
        text += f"\nVersión {rep.previous} → {rep.version}" + (" (continuación)" if rep.resumed else "") + "\n"
    print("\n" + text)
    _step_summary(text)
    return 1 if rep.failures else 0


def cmd_release(args: argparse.Namespace) -> int:
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    kind, notes = _kind_and_notes(cfg, cwd, args.bump)
    if kind is None:
        return 0
    try:
        publisher = releases.from_env(dry_run=args.dry_run)
    except releases.PublishError as e:
        print(f"[atalaya] {e}", file=sys.stderr)
        return 2
    try:
        rep = release.run_release(cfg, cwd, kind, notes, publisher, push=not args.dry_run)
    except release.VersionError as e:
        print(f"[atalaya] {e}", file=sys.stderr)
        return 2
    return _finish_release(cfg, rep, args.dry_run)


def _output(**values: str) -> None:
    """Salidas para el siguiente job de GitHub Actions (y por pantalla)."""
    path = os.environ.get("GITHUB_OUTPUT")
    for key, value in values.items():
        print(f"{key}: {value}")
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                if "\n" in value:
                    fh.write(f"{key}<<ATALAYA_EOF\n{value}\nATALAYA_EOF\n")
                else:
                    fh.write(f"{key}={value}\n")


def cmd_release_plan(args: argparse.Namespace) -> int:
    """Fase 1 (Linux): qué versión sale, con qué notas y en qué sistemas hay que compilar. No toca nada."""
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    if cfg.release is None:
        print("[atalaya] este atalaya.toml no tiene [release]", file=sys.stderr)
        return 2
    kind, notes = _kind_and_notes(cfg, cwd, args.bump)
    if kind is None:
        _output(proceed="false")
        return 0
    try:
        t = release.plan_target(cfg, cwd, kind)
    except release.VersionError as e:
        print(f"[atalaya] {e}", file=sys.stderr)
        return 2
    _output(proceed="true", previous=t.current, version=t.version, code=str(t.code if t.code is not None else ""),
            tag=t.tag, resumed=str(t.resumed).lower(), platforms=json.dumps(cfg.release.platforms),
            notes=notes or "-")
    return 0


def _target(args: argparse.Namespace) -> release.Target:
    return release.Target(args.previous, args.version, int(args.code) if args.code else None,
                          args.tag, args.resumed == "true")


def cmd_release_build(args: argparse.Namespace) -> int:
    """Fase 2 (en cada sistema): pone la versión, compila y comprueba lo de este sistema y deja los ficheros."""
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    t = _target(args)
    rep = release.ReleaseReport(app_id=cfg.app_id, version=t.version, previous=t.current, resumed=t.resumed)
    if not t.resumed:
        release.write_version(cfg.release, cwd, t.version, t.code)
    files = release.build_platform(cfg, cwd, t, args.platform, rep)
    if files is None:
        return _finish_release(cfg, rep, False)  # issue y aviso desde el sistema que ha fallado
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    # la web de [pages] se compila en Linux y viaja empaquetada hasta la fase de publicación
    if args.platform == config.DEFAULT_RUNNER and not release.build_site(cfg, cwd, t, rep, out / pages.BUNDLE):
        return _finish_release(cfg, rep, False)
    for f in files:
        shutil.copy2(f, out / f.name)
    print(f"{args.platform}: {', '.join(f.name for f in files) or '(nada que publicar)'}")
    return _finish_release(cfg, rep, False)  # cierra las issues de una compilación que antes falló


def cmd_release_publish(args: argparse.Namespace) -> int:
    """Fase 3 (Linux): commit de la versión, etiqueta, Release con los ficheros de todos los sistemas, después."""
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    t = _target(args)
    notes = os.environ.get("ATALAYA_RELEASE_NOTES", "")
    notes = "" if notes.strip() == "-" else notes
    rep = release.ReleaseReport(app_id=cfg.app_id, version=t.version, previous=t.current, resumed=t.resumed)
    try:
        publisher = releases.from_env(dry_run=False)
    except releases.PublishError as e:
        print(f"[atalaya] {e}", file=sys.stderr)
        return 2
    touched = [] if t.resumed else release.write_version(cfg.release, cwd, t.version, t.code)
    folder = Path(args.files)
    files = sorted((p for p in folder.rglob("*") if p.is_file() and p.name != pages.BUNDLE),
                   key=lambda p: p.name) if folder.exists() else []
    site = next(iter(folder.rglob(pages.BUNDLE)), None) if folder.exists() else None
    release.publish_target(cfg, cwd, t, notes, files, publisher, rep, touched, site=site)
    return _finish_release(cfg, rep, False)


def cmd_pages(args: argparse.Namespace) -> int:
    """Publica la web de [pages] ahora (a mano, o desde [data] publish: escribe «atalaya: publicado» si sube algo)."""
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    if cfg.pages is None:
        print("[atalaya] este atalaya.toml no tiene [pages]", file=sys.stderr)
        return 2
    if cfg.pages.build and not args.no_build:
        step = config.Step(release.BUILD_SITE, cfg.pages.build, cfg.pages.timeout)
        if not runner.run_command("release", step, cwd).ok:
            return 1
    try:
        version = release.read_version(cfg.release, cwd)[0] if cfg.release else ""
        res = pages.publish(cfg, pages.site_dir(cfg, cwd), version, dry_run=args.dry_run)
    except (pages.PagesError, release.VersionError) as e:
        print(f"[atalaya] web: {e}", file=sys.stderr)
        return 1
    print(res.text)
    if res.published:
        print(runner.PUBLISHED_MARK)
    return 0


def cmd_pr(args: argparse.Namespace) -> int:
    title = args.title if args.title is not None else os.environ.get("ATALAYA_PR_TITLE", "")
    labels = [l for l in (args.labels if args.labels is not None else os.environ.get("ATALAYA_PR_LABELS", "")).split(",") if l]
    problem = conventional.check_title(title)
    bump = conventional.bump_for(title, labels)
    lines = [f"## PR: {title}", ""]
    lines.append(f"- Título: {'✅ Conventional Commits' if not problem else '❌ ' + problem}")
    lines.append(f"- Versión al fusionar: **{conventional.LABEL[bump]}**"
                 + (" (por etiqueta)" if any(l in ('major', 'minor', 'patch', 'sin-version') for l in labels) else ""))
    text = "\n".join(lines) + "\n"
    print(text)
    _step_summary(text)
    return 1 if problem else 0


def cmd_notify(args: argparse.Namespace) -> int:
    n = notify.from_env()
    if isinstance(n, notify.Null):
        print("Telegram sin configurar (ATALAYA_TELEGRAM_TOKEN / ATALAYA_TELEGRAM_CHAT)", file=sys.stderr)
        return 1
    return 0 if n.send(args.text) else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # consolas de Windows sin UTF-8
        except (AttributeError, ValueError):
            pass

    p = argparse.ArgumentParser(prog="atalaya", description="Vigila aplicaciones y gestiona sus issues.")
    p.add_argument("--version", action="version", version=f"atalaya {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="comprueba un atalaya.toml")
    v.add_argument("--config", default="atalaya.toml")
    v.set_defaults(func=cmd_validate)

    c = sub.add_parser("check", help="ejecuta pruebas y datos, y sincroniza las issues")
    c.add_argument("--config", default="atalaya.toml")
    c.add_argument("--publish", action="store_true", help="si los datos cambian y todo pasa, haz commit y publícalos")
    c.add_argument("--dry-run", action="store_true", help="no toques issues ni notifiques: solo dilo")
    c.add_argument("--no-issues", action="store_true", help="no sincronices issues")
    c.add_argument("--audit", action="store_true",
                   help="añade las comprobaciones comunes ([audit]: vulnerabilidades en las dependencias)")
    c.add_argument("--report", help="guarda el informe en JSON")
    c.set_defaults(func=cmd_check)

    r = sub.add_parser("release", help="sube la versión, compila, etiqueta y publica la Release")
    r.add_argument("--config", default="atalaya.toml")
    r.add_argument("--bump", default="patch", choices=("auto",) + release.BUMPS)
    r.add_argument("--dry-run", action="store_true", help="compila y dice qué haría, sin subir nada")
    r.set_defaults(func=cmd_release)

    def phase_args(x: argparse.ArgumentParser) -> None:
        x.add_argument("--config", default="atalaya.toml")
        x.add_argument("--previous", default="")
        x.add_argument("--version", required=True)
        x.add_argument("--code", default="")
        x.add_argument("--tag", required=True)
        x.add_argument("--resumed", default="false", choices=("true", "false"))

    rp = sub.add_parser("release-plan", help="CI: qué versión sale y en qué sistemas se compila (no toca nada)")
    rp.add_argument("--config", default="atalaya.toml")
    rp.add_argument("--bump", default="auto", choices=("auto",) + release.BUMPS)
    rp.set_defaults(func=cmd_release_plan)
    rb = sub.add_parser("release-build", help="CI: compila y comprueba lo de un sistema y deja los ficheros")
    phase_args(rb)
    rb.add_argument("--platform", required=True, help="ubuntu-latest, windows-latest…")
    rb.add_argument("--out", required=True, help="carpeta donde dejar los ficheros")
    rb.set_defaults(func=cmd_release_build)
    rq = sub.add_parser("release-publish", help="CI: commit de la versión, etiqueta y Release con todos los ficheros")
    phase_args(rq)
    rq.add_argument("--files", required=True, help="carpeta con los ficheros de todos los sistemas")
    rq.set_defaults(func=cmd_release_publish)

    g = sub.add_parser("pages", help="publica la web de [pages] en GitHub Pages (si ha cambiado)")
    g.add_argument("--config", default="atalaya.toml")
    g.add_argument("--dry-run", action="store_true", help="compila y dice qué haría, sin subir nada")
    g.add_argument("--no-build", action="store_true", help="la web ya está compilada: no ejecutes «build»")
    g.set_defaults(func=cmd_pages)

    q = sub.add_parser("pr", help="comprueba el título de una PR y dice qué versión saldrá al fusionarla")
    q.add_argument("--title")
    q.add_argument("--labels")
    q.set_defaults(func=cmd_pr)

    n = sub.add_parser("notify", help="envía un mensaje por Telegram")
    n.add_argument("text")
    n.set_defaults(func=cmd_notify)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except config.ConfigError as e:
        print(f"Configuración no válida: {e}", file=sys.stderr)
        return 2
