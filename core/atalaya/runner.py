"""Ejecuta los pasos de un atalaya.toml y produce un informe.

Orden: preparación → actualizar datos → verificar datos → pruebas → (si los datos cambiaron y
todo pasó) commit de los datos → publicar datos.
"""
from __future__ import annotations

import collections
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field

from .config import Config, Step

TAIL_LINES = 150
PUBLISHED_MARK = "atalaya: publicado"

KIND_LABEL = {
    "setup": "preparación",
    "data": "datos",
    "check": "prueba",
    "publish": "publicación",
    "release": "versión",
    "audit": "auditoría",
}


@dataclass
class StepResult:
    kind: str
    name: str
    command: str
    ok: bool
    exit_code: int | None
    seconds: float
    timed_out: bool = False
    output_tail: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"

    @property
    def label(self) -> str:
        return f"{KIND_LABEL.get(self.kind, self.kind)} · {self.name}"


@dataclass
class Report:
    app_id: str
    results: list[StepResult] = field(default_factory=list)
    data_changed: bool = False
    data_published: bool = False

    @property
    def failures(self) -> list[StepResult]:
        return [r for r in self.results if not r.ok]

    @property
    def status(self) -> str:
        if self.failures:
            return "fallo"
        if self.data_published:
            return "datos-publicados"
        if self.data_changed:
            return "datos-cambiados"
        return "ok"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status
        return d


def _in_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # Windows: cmd.exe y todo lo que haya lanzado
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def shell_join(args: list[str]) -> str:
    return shlex.join(args) if os.name == "posix" else subprocess.list2cmdline(args)


def _command(step: Step) -> tuple[str | list[str], bool]:
    """Cómo lanzar el paso. En Windows (runs-on windows-…) se usa el bash de Git por defecto, así los pasos se
    escriben igual que en Linux; «shell = "pwsh"» o «"cmd"» si hace falta."""
    shell = step.shell or ("bash" if os.name == "nt" and step.platform.startswith("windows") else "")
    if shell == "bash":
        git_bash = r"C:\Program Files\Git\bin\bash.exe"
        exe = git_bash if os.name == "nt" and os.path.exists(git_bash) else "bash"
        return [exe, "-c", step.run], False
    if shell == "pwsh":
        return ["pwsh", "-NoProfile", "-NonInteractive", "-Command", step.run], False
    if shell == "cmd":
        return ["cmd", "/d", "/c", step.run], False
    return step.run, True


def run_command(kind: str, step: Step, cwd: str, env: dict | None = None, echo: bool = True) -> StepResult:
    tail: collections.deque[str] = collections.deque(maxlen=TAIL_LINES)
    label = f"{KIND_LABEL.get(kind, kind)} · {step.name}"
    print(f"::group::{label}" if _in_ci() else f"== {label}: {step.run}", flush=True)
    start = time.monotonic()
    extra = {"start_new_session": True} if os.name == "posix" else {}
    command, use_shell = _command(step)
    try:
        proc = subprocess.Popen(
            command, shell=use_shell, cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", **extra,
        )
    except OSError as e:
        return StepResult(kind, step.name, step.run, False, None, 0.0, output_tail=f"No se pudo lanzar: {e}")

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            tail.append(line.rstrip("\r\n"))
            if echo:
                sys.stdout.write(line)
        sys.stdout.flush()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        code: int | None = proc.wait(timeout=step.timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill(proc)
        proc.wait()
        code = None
    reader.join(timeout=5)
    if proc.stdout and not reader.is_alive():
        proc.stdout.close()
    seconds = round(time.monotonic() - start, 1)
    if _in_ci():
        print("::endgroup::", flush=True)
    ok = code == 0 and not timed_out
    verdict = "OK" if ok else ("TIEMPO AGOTADO" if timed_out else f"FALLO (código {code})")
    print(f"   {label}: {verdict} en {seconds}s", flush=True)
    if timed_out:
        tail.append(f"[atalaya] Tiempo agotado tras {step.timeout}s")
    return StepResult(kind, step.name, step.run, ok, code, seconds, timed_out, "\n".join(tail))


def git_changed(paths: tuple[str, ...], cwd: str) -> bool:
    out = subprocess.run(
        ["git", "status", "--porcelain", "--", *paths],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if out.returncode != 0:
        raise RuntimeError(f"git status falló: {out.stderr.strip()}")
    return bool(out.stdout.strip())


def run_all(cfg: Config, cwd: str, *, publish: bool = False, env: dict | None = None, echo: bool = True) -> Report:
    report = Report(app_id=cfg.app_id)

    def do(kind: str, step: Step) -> bool:
        for attempt in range(step.retries + 1):
            if attempt:
                print(f"   reintento {attempt} de {step.retries}", flush=True)
                time.sleep(min(60, 10 * attempt))
            result = run_command(kind, step, cwd, env, echo)
            if result.ok:
                break
        report.results.append(result)
        return result.ok

    for step in cfg.setup:
        if not do("setup", step):
            return report  # sin entorno no tiene sentido seguir

    data_ok = True
    if cfg.data:
        d = cfg.data
        data_ok = do("data", Step("actualizar", d.update, d.timeout))
        if data_ok and d.verify:
            data_ok = do("data", Step("verificar", d.verify, d.timeout))
        if data_ok:
            try:
                report.data_changed = git_changed(d.paths, cwd)
            except RuntimeError as e:
                report.results.append(StepResult("data", "detectar cambios", "git status", False, None, 0.0, output_tail=str(e)))
                data_ok = False

    for step in cfg.checks:
        do("check", step)

    if not (cfg.data and publish and not report.failures):
        return report

    d = cfg.data
    if report.data_changed and d.commit:
        paths = list(d.paths)
        commit = " && ".join([
            shell_join(["git", "add", "--", *paths]),
            shell_join(["git", "commit", "-m", d.commit_message, "--", *paths]),
            shell_join(["git", "push", "origin", f"HEAD:{cfg.default_branch}"]),
        ])
        if not do("publish", Step("commit de los datos", commit, 10 * 60, retries=1)):
            return report
    if not (report.data_changed or d.publish_when == "always"):
        return report
    if d.publish:
        if not do("publish", Step("publicar datos", d.publish, d.timeout, retries=1)):
            return report
        last = report.results[-1]
        report.data_published = report.data_changed if d.publish_when == "changed" else any(
            line.strip() == PUBLISHED_MARK for line in last.output_tail.splitlines())
    else:
        report.data_published = report.data_changed
    return report
