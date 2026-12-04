"""Conventional Commits y qué versión toca (docs/flujo-git.md). Una sola regla para la CI, el release, el
dashboard y el agente.

  feat            → minor        fix, perf, data         → patch
  tipo! / «BREAKING CHANGE:» → major
  chore, docs, ci, build, test, refactor, style, revert → sin versión
  Etiquetas de la PR mandan: «major», «minor», «patch», «sin-version».
"""
from __future__ import annotations

import re

TYPES = {
    "feat": "minor", "fix": "patch", "perf": "patch", "data": "patch",
    "chore": "none", "docs": "none", "ci": "none", "build": "none", "test": "none",
    "refactor": "none", "style": "none", "revert": "patch",
}
TITLE = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)\s][^)]*)\))?(?P<bang>!)?: (?P<desc>\S.*)$")
MAX_TITLE = 72


def check_title(title: str) -> str | None:
    """None si el título sigue Conventional Commits; si no, el motivo."""
    title = title.strip()
    m = TITLE.match(title)
    if not m:
        return "formato: «tipo(alcance): descripción», p. ej. «fix(offline): atiende v2:ai_hint»"
    if m["type"] not in TYPES:
        return f"tipo «{m['type']}» desconocido (válidos: {', '.join(TYPES)})"
    if len(title) > MAX_TITLE:
        return f"demasiado largo ({len(title)} > {MAX_TITLE})"
    if m["desc"].endswith("."):
        return "sin punto final"
    return None


def bump_for(title: str, labels: list[str] | tuple[str, ...] = (), body: str = "") -> str:
    """'major', 'minor', 'patch' o 'none'. Un título que no es convencional saca patch (lo seguro)."""
    labels = {l.strip().lower() for l in labels}
    if "sin-version" in labels:
        return "none"
    for b in ("major", "minor", "patch"):
        if b in labels:
            return b
    m = TITLE.match(title.strip())
    if not m:
        return "patch"
    if m["bang"] or re.search(r"(?m)^BREAKING[ -]CHANGE:", body or ""):
        return "major"
    return TYPES.get(m["type"], "patch")


BUMPS = ("patch", "minor", "major")
BUMP_ORDER = ("none", "patch", "minor", "major")


def bump(version: str, kind: str) -> str:
    """La versión siguiente. «1.15» sigue con dos cifras en las minor (1.16) y pasa a tres en las patch (1.15.1).
    ValueError si la versión o el tipo no valen."""
    if kind not in BUMPS:
        raise ValueError(f"subida desconocida: {kind}")
    parts = [int(p) for p in version.split(".")]
    n = len(parts)
    parts += [0] * (3 - n)
    i = 2 - BUMPS.index(kind)  # patch → 2, minor → 1, major → 0
    parts[i] += 1
    parts[i + 1:] = [0] * (len(parts) - i - 1)
    while len(parts) > max(n, 2) and parts[-1] == 0:
        parts.pop()
    return ".".join(map(str, parts))


def combined_bump(titles: list[str]) -> str:
    """La versión que toca a un grupo de cambios: la mayor de las de cada título."""
    return max((bump_for(t) for t in titles), key=BUMP_ORDER.index, default="none")


LABEL = {"major": "major (cambio incompatible)", "minor": "minor (novedad)", "patch": "patch (arreglo)",
         "none": "ninguna (mantenimiento)"}


# Conventional Commits → secciones de las notas (docs/estilo.md)
SECTIONS = {"feat": "Novedades", "fix": "Arreglos", "perf": "Mejoras", "data": "Datos"}
# «Mantenimiento» (chore, ci, docs, test…) no sale en las notas públicas: al usuario no le dice nada
SECTION_ORDER = ("Novedades", "Arreglos", "Mejoras", "Datos", "Cambios")
CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]*\))?!?:\s*(?P<desc>.+)$")


def format_notes(text: str) -> str:
    """«fix(offline): atiende x» → «### Arreglos\\n- Atiende x». Una línea por cambio, sin párrafos."""
    groups: dict[str, list[str]] = {}
    for line in text.splitlines():
        line = line.strip().lstrip("-*• ").strip()
        if not line:
            continue
        m = CONVENTIONAL.match(line)
        section, desc = (SECTIONS.get(m["type"], "Mantenimiento"), m["desc"]) if m else ("Cambios", line)
        groups.setdefault(section, []).append(desc[:1].upper() + desc[1:].rstrip("."))
    return "\n\n".join(f"### {s}\n" + "\n".join(f"- {d}" for d in groups[s]) for s in SECTION_ORDER if s in groups)
