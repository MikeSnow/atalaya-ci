"""Comprobaciones comunes a todas las apps, sin tener que configurarlas.

Hoy: vulnerabilidades conocidas en las dependencias, con OSV-Scanner (Google). Lee lo que el proyecto ya tiene
(package-lock.json, Cargo.lock, requirements.txt, go.mod, pubspec.lock, conan.lock, submódulos de C/C++…), así que
vale igual para una web, un firmware o una herramienta de escritorio.

Corre en la comprobación de la rama principal (no en la CI de las PR: una vulnerabilidad nueva en una dependencia
no tiene que dejar en rojo las PR). Si supera el umbral de [audit], es un fallo más: issue, aviso y agente.
Si el escáner no se puede usar (sin red, otro sistema), se salta: nunca hace fallar la comprobación por sí mismo.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import time
import urllib.request
from pathlib import Path

from .config import Config
from .runner import StepResult

KIND, NAME = "audit", "vulnerabilidades"
# Versión fijada y huella de cada binario (osv-scanner_SHA256SUMS de la release): no se ejecuta otra cosa.
OSV_VERSION = "2.7.1"
OSV_SHA256 = {
    "linux_amd64": "fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8",
    "linux_arm64": "983d22fbad9724514e3fcc6acc83b5fa64c5ffa6b0d9f510028f22c1b223ff81",
}
LEVELS = ("low", "medium", "high", "critical")
LEVEL_TEXT = {"low": "baja", "medium": "media", "high": "alta", "critical": "crítica", "": "sin puntuar"}
TIMEOUT = 600


def level_of(score: float | None) -> str:
    """Gravedad según la puntuación CVSS."""
    if score is None or score <= 0:
        return ""
    return "critical" if score >= 9 else "high" if score >= 7 else "medium" if score >= 4 else "low"


def _asset() -> str | None:
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    return f"linux_{arch}" if platform.system() == "Linux" and arch else None


def scanner() -> str | None:
    """Ruta de osv-scanner: el instalado, el ya descargado o uno recién descargado (versión y huella fijadas).
    None si no se puede (sin red, sistema sin binario): la auditoría se salta."""
    found = shutil.which("osv-scanner")
    if found:
        return found
    asset = _asset()
    if not asset:
        return None
    cache = Path(os.environ.get("RUNNER_TOOL_CACHE") or Path.home() / ".cache") / "atalaya"
    target = cache / f"osv-scanner-{OSV_VERSION}-{asset}"
    if target.is_file():
        return str(target)
    url = f"https://github.com/google/osv-scanner/releases/download/v{OSV_VERSION}/osv-scanner_{asset}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "atalaya"}), timeout=120) as r:
            data = r.read()
    except OSError as e:
        print(f"[atalaya] auditoría: no se pudo descargar osv-scanner ({e})")
        return None
    if hashlib.sha256(data).hexdigest() != OSV_SHA256[asset]:
        print("[atalaya] auditoría: la huella de osv-scanner no coincide con la fijada: no se ejecuta")
        return None
    try:
        cache.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        tmp.replace(target)
    except OSError as e:
        print(f"[atalaya] auditoría: no se pudo guardar osv-scanner ({e})")
        return None
    return str(target)


def _score(group: dict, vulns: list[dict]) -> float | None:
    try:
        return float(group.get("max_severity") or "")
    except (TypeError, ValueError):
        pass
    words = {"LOW": 2.0, "MODERATE": 5.0, "MEDIUM": 5.0, "HIGH": 8.0, "CRITICAL": 9.5}
    found = [words.get(str((v.get("database_specific") or {}).get("severity", "")).upper()) for v in vulns]
    found = [f for f in found if f]
    return max(found) if found else None


def _fixed(vulns: list[dict], package: str) -> str:
    versions = []
    for v in vulns:
        for affected in v.get("affected") or []:
            if (affected.get("package") or {}).get("name") not in (package, None):
                continue
            for rng in affected.get("ranges") or []:
                versions += [e["fixed"] for e in rng.get("events") or [] if e.get("fixed")]
    return versions[-1] if versions else ""


def parse(report: dict, root: str = "") -> list[dict]:
    """Del JSON de osv-scanner a una lista plana: un elemento por vulnerabilidad (grupo de alias) y paquete."""
    out = []
    for result in report.get("results") or []:
        source = str((result.get("source") or {}).get("path") or "")
        if root and source.startswith(root):
            source = source[len(root):].lstrip("/\\")
        for pkg in result.get("packages") or []:
            info = pkg.get("package") or {}
            by_id = {v.get("id"): v for v in pkg.get("vulnerabilities") or []}
            groups = pkg.get("groups") or [{"ids": [i]} for i in by_id]
            for group in groups:
                ids = [i for i in group.get("ids") or [] if i]
                vulns = [by_id[i] for i in ids if i in by_id]
                score = _score(group, vulns)
                out.append({
                    "package": info.get("name", "?"), "version": info.get("version", ""),
                    "ecosystem": info.get("ecosystem", ""), "ids": ids + list(group.get("aliases") or []),
                    "id": ids[0] if ids else "?", "score": score, "level": level_of(score),
                    "fixed": _fixed(vulns, info.get("name", "")), "source": source.replace("\\", "/"),
                    "summary": next((v.get("summary") for v in vulns if v.get("summary")), "") or "",
                })
    return out


def summarize(found: list[dict], threshold: str, ignore: tuple[str, ...] = ()) -> tuple[bool, str]:
    """(pasa, texto). Fallan las de gravedad igual o mayor que el umbral; el resto se cuenta, sin fallar."""
    ignored = {i.upper() for i in ignore}
    found = [f for f in found if not ({i.upper() for i in f["ids"]} & ignored)]
    limit = LEVELS.index(threshold)
    bad = [f for f in found if f["level"] and LEVELS.index(f["level"]) >= limit]
    rest = len(found) - len(bad)
    bad.sort(key=lambda f: (-(f["score"] or 0), f["package"]))
    lines = []
    for f in bad[:60]:
        score = f"{f['score']:g} " if f["score"] else ""
        lines.append(f"- {f['package']} {f['version']} ({f['ecosystem']}) · {f['id']} · {score}{LEVEL_TEXT[f['level']]}"
                     + (f" · arreglada en {f['fixed']}" if f["fixed"] else " · sin versión arreglada")
                     + (f" · {f['source']}" if f["source"] else "")
                     + (f"\n  {f['summary'][:160]}" if f["summary"] else ""))
    if len(bad) > 60:
        lines.append(f"- … y {len(bad) - 60} más")
    head = (f"{len(bad)} {'vulnerabilidad' if len(bad) == 1 else 'vulnerabilidades'} de gravedad "
            f"{LEVEL_TEXT[threshold]} o mayor en las dependencias" if bad else
            f"Sin vulnerabilidades de gravedad {LEVEL_TEXT[threshold]} o mayor")
    tail = f"\n({rest} de menor gravedad o sin puntuar, que no cuentan)" if rest else ""
    fix = "\nActualiza cada paquete a la versión arreglada (o añade su id a [audit] ignore si no aplica)." if bad else ""
    return not bad, head + ("\n" + "\n".join(lines) if lines else "") + tail + fix


def run(cfg: Config, cwd: str, *, tool: str | None = None) -> StepResult | None:
    """Ejecuta la auditoría de vulnerabilidades. None si está apagada o no se puede ejecutar (se salta)."""
    threshold = cfg.audit.vulnerabilities
    if threshold == "off":
        return None
    tool = tool or scanner()
    if not tool:
        print("[atalaya] auditoría de vulnerabilidades: sin osv-scanner en este sistema, se salta")
        return None
    command = f"osv-scanner {OSV_VERSION} scan source --recursive ."
    start = time.monotonic()
    try:
        out = subprocess.run([tool, "scan", "source", "--recursive", "--format", "json", "."], cwd=cwd,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"[atalaya] auditoría de vulnerabilidades: no se pudo ejecutar ({e}), se salta")
        return None
    seconds = round(time.monotonic() - start, 1)
    # 0: nada · 1: hay vulnerabilidades · 128: no hay nada que mirar (sin dependencias declaradas)
    if out.returncode == 128:
        text = "Sin dependencias que revisar (no hay ficheros de dependencias)."
        print(f"   auditoría · {NAME}: {text}")
        return StepResult(KIND, NAME, command, True, 0, seconds, output_tail=text)
    try:
        report = json.loads(out.stdout[out.stdout.index("{"):])
    except ValueError:
        print(f"[atalaya] auditoría de vulnerabilidades: salida ilegible (código {out.returncode}), se salta:\n"
              + (out.stderr or out.stdout)[-400:])
        return None
    ok, text = summarize(parse(report, str(Path(cwd).resolve())), threshold, cfg.audit.ignore)
    print(f"   auditoría · {NAME}: {'OK' if ok else 'FALLO'} en {seconds}s\n{text}", flush=True)
    return StepResult(KIND, NAME, command, ok, 0 if ok else 1, seconds, output_tail=text)
