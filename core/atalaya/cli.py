"""Línea de órdenes:

    python -m atalaya validate [--config atalaya.toml]
    python -m atalaya check    [--config atalaya.toml] [--publish] [--dry-run] [--no-issues] [--report r.json]
    python -m atalaya release  [--config atalaya.toml] [--bump auto|patch|minor|major] [--dry-run]
                               (notas/título en ATALAYA_RELEASE_NOTES; etiquetas en ATALAYA_PR_LABELS)
    python -m atalaya pr       [--title "fix: …"] [--labels a,b]   (o ATALAYA_PR_TITLE / ATALAYA_PR_LABELS)
    python -m atalaya notify   "texto"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, config, conventional, issues, notify, providers, release, releases, runner, tokens


def _summary(cfg: config.Config, rep: runner.Report, sync: issues.SyncResult | None) -> str:
    icon = {"ok": "✅", "datos-publicados": "🔄", "datos-cambiados": "📝", "fallo": "❌",
            "version-publicada": "🚀"}[rep.status]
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


def cmd_validate(args: argparse.Namespace) -> int:
    cfg = config.load(args.config)
    print(f"{args.config}: válido · app «{cfg.app_id}» ({cfg.name}) en {cfg.provider}:{cfg.code_repo or '-'}")
    print(f"  preparación: {len(cfg.setup)} · pruebas: {len(cfg.checks)} · datos: {'sí' if cfg.data else 'no'}"
          f" · agente: {'sí' if cfg.agent.enabled else 'no'}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    rep = runner.run_all(cfg, cwd, publish=args.publish)

    sync = None
    if not args.no_issues:
        provider = providers.make_provider(cfg.provider, cfg.code_repo, dry_run=args.dry_run)
        notifier = notify.Null() if args.dry_run else notify.from_env(cfg.telegram)
        try:
            sync = issues.sync(cfg, rep, provider, notifier)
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
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text)
    if args.report:
        Path(args.report).write_text(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if rep.failures else 0


def cmd_release(args: argparse.Namespace) -> int:
    cfg = config.load(args.config)
    cwd = str(Path(args.config).resolve().parent)
    notes = os.environ.get("ATALAYA_RELEASE_NOTES", "")
    kind = args.bump
    if not notes.strip() and cfg.release:
        # «Publicar» (lanzado a mano, sin notas): una versión con todo lo fusionado desde la anterior
        titles = release.pending_titles(cfg.release, cwd)
        if titles is not None:  # None: primera versión o continuar una a medias (lo decide run_release)
            if not titles:
                print("No hay cambios fusionados desde la última versión: nada que publicar.")
                return 0
            notes = "\n".join(titles)
            print(f"Cambios desde la última versión ({len(titles)}):\n" + "\n".join(f"  - {t}" for t in titles))
            if kind == "auto":
                kind = release.combined_bump(titles)
                print(f"Versión según los cambios: {conventional.LABEL[kind]}")
                if kind == "none":
                    print("Solo hay mantenimiento: no se publica versión (elige patch para forzarla).")
                    return 0
    if kind == "auto":
        labels = [l for l in os.environ.get("ATALAYA_PR_LABELS", "").split(",") if l]
        kind = conventional.bump_for(notes.splitlines()[0] if notes else "", labels)
        print(f"Versión según la PR: {conventional.LABEL[kind]}")
        if kind == "none":
            print("No se publica versión.")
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

    sync = None
    if not args.dry_run:
        provider = providers.make_provider(cfg.provider, cfg.code_repo)
        notifier = notify.from_env(cfg.telegram)
        try:
            sync = issues.sync(cfg, rep, provider, notifier)
        except providers.ProviderError as e:
            print(f"[atalaya] No se han podido actualizar las issues: {e}", file=sys.stderr)
        if rep.url and not rep.failures:
            notifier.send(f"🚀 {cfg.name} {rep.version} publicada\n{rep.url}")

    text = _summary(cfg, rep, sync)
    if rep.version:
        text += f"\nVersión {rep.previous} → {rep.version}" + (" (continuación)" if rep.resumed else "") + "\n"
    print("\n" + text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text)
    return 1 if rep.failures else 0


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
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text)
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
    c.add_argument("--report", help="guarda el informe en JSON")
    c.set_defaults(func=cmd_check)

    r = sub.add_parser("release", help="sube la versión, compila, etiqueta y publica la Release")
    r.add_argument("--config", default="atalaya.toml")
    r.add_argument("--bump", default="patch", choices=("auto",) + release.BUMPS)
    r.add_argument("--dry-run", action="store_true", help="compila y dice qué haría, sin subir nada")
    r.set_defaults(func=cmd_release)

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
