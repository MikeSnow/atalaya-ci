"""git por SSH con una clave de despliegue de GitHub: para subir a otro repo sin tokens que caduquen.

La clave (el texto del secreto) vive en un fichero temporal solo mientras se usa. Las huellas de github.com se
leen de su API por HTTPS: no se acepta a ciegas la primera que llegue.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path


class SSHError(Exception):
    pass


def known_hosts(token: str = "") -> str:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "atalaya"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request("https://api.github.com/meta", headers=headers)
        with urllib.request.urlopen(req, timeout=30) as r:
            keys = json.load(r).get("ssh_keys") or []
    except (OSError, ValueError) as e:
        raise SSHError(f"no se pudieron leer las huellas SSH de github.com ({e})") from None
    if not keys:
        raise SSHError("la API de GitHub no ha dado huellas SSH")
    return "".join(f"github.com {k}\n" for k in keys)


def remote(repo: str) -> str:
    return f"git@github.com:{repo}.git"


@contextlib.contextmanager
def deploy_key(key: str, base: dict | None = None, hosts: str | None = None):
    """Entorno para lanzar git con esa clave (GIT_SSH_COMMAND). Al salir, la clave se borra del disco."""
    env = dict(base if base is not None else os.environ)
    folder = Path(tempfile.mkdtemp(prefix="atalaya-ssh-"))
    try:
        os.chmod(folder, 0o700)
        ident = folder / "id"
        # sin CR y con un salto de línea final: una clave guardada desde Windows llega con CRLF y ssh la rechaza
        ident.write_bytes(key.replace("\r", "").strip().encode() + b"\n")
        os.chmod(ident, 0o600)
        if hosts is None:
            hosts = known_hosts(env.get("GITHUB_TOKEN", ""))
        (folder / "known_hosts").write_text(hosts, encoding="utf-8")
        env["GIT_SSH_COMMAND"] = (f'ssh -i "{ident.as_posix()}" -o IdentitiesOnly=yes -o BatchMode=yes '
                                  f'-o UserKnownHostsFile="{(folder / "known_hosts").as_posix()}" '
                                  "-o StrictHostKeyChecking=yes")
        yield env
    finally:
        shutil.rmtree(folder, ignore_errors=True)
