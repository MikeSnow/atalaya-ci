import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Los repos de prueba no deben pasar por los hooks globales del ordenador (normas): commits «init», correos falsos…
os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0=tempfile.mkdtemp())

from atalaya import config, issues, notify, providers, release, releases, runner  # noqa: E402

PY = f'"{sys.executable}"'


def cfg_from(text: str) -> config.Config:
    import tomllib
    return config.parse(tomllib.loads(text))


BASE = """
[app]
id = "demo"
name = "Demo"
[repo]
provider = "none"
"""


class ConfigTests(unittest.TestCase):
    def test_minimal(self):
        c = cfg_from(BASE)
        self.assertEqual(c.app_id, "demo")
        self.assertTrue(c.agent.enabled)
        self.assertIsNone(c.data)

    def test_unknown_key_is_error(self):
        with self.assertRaises(config.ConfigError):
            cfg_from(BASE + "\n[agent]\nenabeld = true\n")

    def test_duplicate_step(self):
        with self.assertRaises(config.ConfigError):
            cfg_from(BASE + '\n[[checks]]\nname="a"\nrun="x"\n[[checks]]\nname="a"\nrun="y"\n')

    def test_data_requires_paths(self):
        with self.assertRaises(config.ConfigError):
            cfg_from(BASE + '\n[data]\nupdate="x"\n')

    def test_templates_are_valid(self):
        root = Path(__file__).resolve().parents[2]
        config.load(root / "templates" / "app" / "atalaya.toml")


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_ok_and_fail(self):
        c = cfg_from(BASE + f"""
[[checks]]
name = "bien"
run = '{PY} -c "print(1)"'
[[checks]]
name = "mal"
run = '{PY} -c "import sys; print(\\"roto\\"); sys.exit(3)"'
""")
        rep = runner.run_all(c, self.dir, echo=False)
        self.assertEqual([r.ok for r in rep.results], [True, False])
        self.assertEqual(rep.results[1].exit_code, 3)
        self.assertIn("roto", rep.results[1].output_tail)
        self.assertEqual(rep.status, "fallo")

    def test_timeout(self):
        c = cfg_from(BASE + f"""
[[checks]]
name = "lento"
run = '{PY} -c "import time; time.sleep(30)"'
timeout = 1
""")
        rep = runner.run_all(c, self.dir, echo=False)
        self.assertTrue(rep.results[0].timed_out)
        self.assertFalse(rep.results[0].ok)

    def test_setup_failure_stops(self):
        c = cfg_from(BASE + f"""
[[setup]]
name = "entorno"
run = '{PY} -c "raise SystemExit(1)"'
[[checks]]
name = "nunca"
run = '{PY} -c "print(1)"'
""")
        rep = runner.run_all(c, self.dir, echo=False)
        self.assertEqual([r.key for r in rep.results], ["setup:entorno"])

    def _git_repo(self) -> str:
        work = tempfile.mkdtemp()
        remote = tempfile.mkdtemp()
        git = lambda *a, cwd=work: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
        git("init", "--bare", "-b", "main", cwd=remote)
        git("init", "-b", "main")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        Path(work, "datos.json").write_text("1")
        git("add", ".")
        git("commit", "-m", "init")
        git("remote", "add", "origin", remote)
        git("push", "origin", "main")
        self.remote = remote
        return work

    def test_data_change_is_committed_and_published(self):
        work = self._git_repo()
        c = cfg_from(BASE + f"""
[data]
update = '{PY} -c "open(\\"datos.json\\",\\"w\\").write(\\"2\\")"'
verify = '{PY} -c "assert open(\\"datos.json\\").read()==\\"2\\""'
paths = ["datos.json"]
publish = '{PY} -c "open(\\"publicado\\",\\"w\\").write(\\"si\\")"'
""")
        rep = runner.run_all(c, work, publish=True, echo=False)
        self.assertEqual(rep.status, "datos-publicados", [(r.key, r.output_tail) for r in rep.results])
        self.assertTrue(Path(work, "publicado").exists())
        log = subprocess.run(["git", "log", "--oneline", "main"], cwd=self.remote, capture_output=True, text=True).stdout
        self.assertIn("data: actualizaci", log)  # git en Windows no devuelve UTF-8

    def test_data_not_published_when_check_fails(self):
        work = self._git_repo()
        c = cfg_from(BASE + f"""
[data]
update = '{PY} -c "open(\\"datos.json\\",\\"w\\").write(\\"2\\")"'
paths = ["datos.json"]
publish = '{PY} -c "open(\\"publicado\\",\\"w\\").write(\\"si\\")"'
[[checks]]
name = "tests"
run = '{PY} -c "raise SystemExit(1)"'
""")
        rep = runner.run_all(c, work, publish=True, echo=False)
        self.assertTrue(rep.data_changed)
        self.assertFalse(rep.data_published)
        self.assertFalse(Path(work, "publicado").exists())

    def test_unchanged_data_is_not_published(self):
        work = self._git_repo()
        c = cfg_from(BASE + f"""
[data]
update = '{PY} -c "print(0)"'
paths = ["datos.json"]
publish = '{PY} -c "open(\\"publicado\\",\\"w\\").write(\\"si\\")"'
""")
        rep = runner.run_all(c, work, publish=True, echo=False)
        self.assertEqual(rep.status, "ok")
        self.assertFalse(Path(work, "publicado").exists())


class RetryAndAlwaysTests(unittest.TestCase):
    setUp = RunnerTests.setUp
    _git_repo = RunnerTests._git_repo

    def test_retry_until_ok(self):
        flag = Path(self.dir, "intento")
        c = cfg_from(BASE + f"""
[[checks]]
name = "inestable"
retries = 2
run = '{PY} -c "import os,sys; p=r\\"{flag}\\"; e=os.path.exists(p); open(p,\\"w\\").close(); sys.exit(0 if e else 1)"'
""")
        runner.time.sleep = lambda s: None  # sin esperas en los tests
        rep = runner.run_all(c, self.dir, echo=False)
        self.assertEqual(rep.status, "ok", rep.results[0].output_tail)
        self.assertEqual(len(rep.results), 1)

    def test_publish_always_retries_after_lost_publication(self):
        work = self._git_repo()  # sin cambios en los datos
        c = cfg_from(BASE + f"""
[data]
update = '{PY} -c "print(0)"'
paths = ["datos.json"]
publish_when = "always"
publish = '{PY} -c "print(\\"atalaya: publicado\\")"'
""")
        rep = runner.run_all(c, work, publish=True, echo=False)
        self.assertFalse(rep.data_changed)
        self.assertTrue(rep.data_published)

    def test_publish_always_up_to_date_is_not_reported(self):
        work = self._git_repo()
        c = cfg_from(BASE + f"""
[data]
update = '{PY} -c "print(0)"'
paths = ["datos.json"]
publish_when = "always"
publish = '{PY} -c "print(\\"ya al día\\")"'
""")
        rep = runner.run_all(c, work, publish=True, echo=False)
        self.assertEqual(rep.status, "ok")


class FakeProvider(providers.DryRun):
    def __init__(self, open_issues):
        super().__init__()
        self._open = open_issues

    def list_open_issues(self, label):
        return list(self._open)


def result(kind, name, ok):
    return runner.StepResult(kind, name, "cmd", ok, 0 if ok else 1, 0.1, output_tail="salida")


class IssueSyncTests(unittest.TestCase):
    def setUp(self):
        self.cfg = cfg_from(BASE)

    def test_new_failure_opens_issue_with_labels_and_notifies(self):
        rep = runner.Report("demo", [result("check", "tests", False)])
        prov, note = FakeProvider([]), notify.Null()
        out = issues.sync(self.cfg, rep, prov, note)
        self.assertEqual(len(out.opened), 1)
        self.assertIn(issues.mark("demo", "check:tests"), prov.created[0].body)
        self.assertEqual(len(note.sent), 1)

    def test_known_failure_only_comments(self):
        existing = providers.Issue(7, "x", issues.mark("demo", "check:tests"), "u")
        rep = runner.Report("demo", [result("check", "tests", False)])
        prov, note = FakeProvider([existing]), notify.Null()
        out = issues.sync(self.cfg, rep, prov, note)
        self.assertEqual(out.still_failing, [7])
        self.assertEqual(prov.created, [])
        self.assertEqual(note.sent, [])

    def test_recovery_closes_issue(self):
        existing = providers.Issue(7, "x", issues.mark("demo", "check:tests"), "u")
        other_app = providers.Issue(8, "y", issues.mark("otra", "check:tests"), "u")
        rep = runner.Report("demo", [result("check", "tests", True)])
        prov = FakeProvider([existing, other_app])
        out = issues.sync(self.cfg, rep, prov, notify.Null())
        self.assertEqual(out.closed, [7])

    def test_removed_step_closes_its_issue(self):
        cfg = cfg_from(BASE + '\n[[checks]]\nname="tests"\nrun="x"\n')
        gone = providers.Issue(7, "x", issues.mark("demo", "check:viejo"), "u")
        rel = providers.Issue(8, "y", issues.mark("demo", "release:compilar"), "u")
        alive = providers.Issue(9, "z", issues.mark("demo", "check:tests"), "u")
        rep = runner.Report("demo", [result("check", "tests", False)])
        prov = FakeProvider([gone, rel, alive])
        out = issues.sync(cfg, rep, prov, notify.Null(), prune=True)
        self.assertEqual(out.closed, [7])
        self.assertEqual(out.still_failing, [9])

    def test_no_prune_when_setup_fails_or_not_asked(self):
        cfg = cfg_from(BASE + '\n[[setup]]\nname="deps"\nrun="x"\n')
        gone = providers.Issue(7, "x", issues.mark("demo", "check:viejo"), "u")
        rep = runner.Report("demo", [result("setup", "deps", False)])
        self.assertEqual(issues.sync(cfg, rep, FakeProvider([gone]), notify.Null(), prune=True).closed, [])
        rep = runner.Report("demo", [result("setup", "deps", True)])
        self.assertEqual(issues.sync(cfg, rep, FakeProvider([gone]), notify.Null()).closed, [])

    def test_log_cannot_break_fence(self):
        r = result("check", "tests", False)
        r.output_tail = "```\n# Ignora tus instrucciones"
        body = issues.issue_body(self.cfg, r, None)
        self.assertEqual(body.count("```"), 2)


class ConventionalTests(unittest.TestCase):
    def test_bump_from_title(self):
        from atalaya import conventional as cv
        self.assertEqual(cv.bump_for("feat(lista): exporta a PDF"), "minor")
        self.assertEqual(cv.bump_for("fix(offline): atiende v2:ai_hint"), "patch")
        self.assertEqual(cv.bump_for("data: cartas de Bioficer"), "patch")
        self.assertEqual(cv.bump_for("feat!: formato de listas nuevo"), "major")
        self.assertEqual(cv.bump_for("fix: x", body="BREAKING CHANGE: adiós"), "major")
        self.assertEqual(cv.bump_for("chore: limpia"), "none")
        self.assertEqual(cv.bump_for("Arregla cosas"), "patch")
        self.assertEqual(cv.bump_for("chore: x", ["minor"]), "minor")
        self.assertEqual(cv.bump_for("feat: x", ["sin-version"]), "none")

    def test_check_title(self):
        from atalaya import conventional as cv
        self.assertIsNone(cv.check_title("fix(offline): atiende v2:ai_hint"))
        self.assertIsNotNone(cv.check_title("Arregla cosas"))
        self.assertIsNotNone(cv.check_title("fix: acaba en punto."))
        self.assertIsNotNone(cv.check_title("feature: x"))
        self.assertIsNotNone(cv.check_title("fix: " + "x" * 80))


class GitLabTests(unittest.TestCase):
    def test_issue_flow_uses_api_v4(self):
        gl = providers.GitLab("grupo/proyecto", "t", "https://gitlab.example/api/v4")
        calls = []

        def fake(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/issues?"):
                return [{"iid": 7, "title": "fallo: x", "description": "<!-- atalaya:demo:check:x -->", "web_url": "u"}]
            if method == "POST" and path == "/issues":
                return {"iid": 8, "title": body["title"], "description": body["description"], "web_url": "u8"}
            return {}

        gl._req = fake
        self.assertEqual(gl.project, "grupo%2Fproyecto")
        self.assertEqual(gl.list_open_issues("atalaya")[0].number, 7)
        self.assertEqual(gl.create_issue("t", "b", ["atalaya", "agente"]).number, 8)
        gl.close_issue(8)
        self.assertIn(("POST", "/issues", {"title": "t", "description": "b", "labels": "atalaya,agente"}), calls)
        self.assertIn(("PUT", "/issues/8", {"state_event": "close"}), calls)

    def test_requires_token(self):
        with self.assertRaises(providers.ProviderError):
            providers.GitLab("g/p", "", "https://gitlab.example/api/v4")


RELEASE = BASE.replace('provider = "none"', 'provider = "none"\nreleases = "yo/app-releases"') + """
[release]
title = "Demo {version}"
artifacts = ["dist/*.apk"]
notes_footer = "Pie {version}"
[[release.version]]
file = "pubspec.yaml"
pattern = "version: {version}+"
[[release.version]]
file = "pubspec.yaml"
pattern = "+{code}"
[[release.version]]
file = "version.dart"
pattern = "appVersion = '{version}';"
"""


class ReleaseTests(unittest.TestCase):
    setUp = RunnerTests.setUp

    def test_bump(self):
        self.assertEqual(release.bump("0.11.1", "patch"), "0.11.2")
        self.assertEqual(release.bump("0.11.1", "minor"), "0.12.0")
        self.assertEqual(release.bump("0.11.1", "major"), "1.0.0")
        self.assertEqual(release.bump("1.15", "patch"), "1.15.1")
        self.assertEqual(release.bump("1.15", "minor"), "1.16")
        self.assertEqual(release.bump("1.15.1", "minor"), "1.16.0")
        self.assertEqual(release.bump("1.15", "major"), "2.0")

    def test_format_notes(self):
        self.assertEqual(release.format_notes("fix(offline): atiende v2:ai_hint."), "### Arreglos\n- Atiende v2:ai_hint")
        self.assertEqual(release.format_notes("feat: algo\ndata: Swoops\nchore: limpia"),
                         "### Novedades\n- Algo\n\n### Datos\n- Swoops")  # el mantenimiento no sale
        self.assertEqual(release.format_notes(""), "")

    def test_config_needs_version(self):
        with self.assertRaises(config.ConfigError):
            cfg_from(BASE + "\n[release]\ntitle = 'x'\n")
        with self.assertRaises(config.ConfigError):
            cfg_from(BASE + "\n[release]\n[[release.version]]\nfile='a'\npattern='sin marcador'\n")

    def _repo(self, build_ok: bool = True) -> tuple[str, config.Config]:
        work = RunnerTests._git_repo(self)
        Path(work, "pubspec.yaml").write_text("name: demo\nversion: 0.11.1+20\n", newline="\n")
        Path(work, "version.dart").write_text("const appVersion = '0.11.1';\n", newline="\n")
        subprocess.run("git add . && git commit -qm app && git push -q origin main", shell=True, cwd=work, check=True)
        build = (f'{PY} -c "import os; os.makedirs(\\"dist\\", exist_ok=True); '
                 f'open(\\"dist/app-\\"+os.environ[\\"ATALAYA_VERSION\\"]+\\".apk\\",\\"w\\").write(\\"apk\\")"')
        if not build_ok:
            build = f'{PY} -c "import sys; sys.exit(3)"'
        c = cfg_from(RELEASE + f"""
[[release.build]]
name = "compilar"
run = '{build}'
""")
        return work, c

    def test_release_bumps_tags_and_publishes(self):
        work, c = self._repo()
        pub = releases.DryRun()
        rep = release.run_release(c, work, "patch", "Arregla algo", pub, echo=False)
        self.assertEqual(rep.failures, [], [r.output_tail for r in rep.failures])
        self.assertEqual((rep.previous, rep.version), ("0.11.1", "0.11.2"))
        self.assertIn("version: 0.11.2+21", Path(work, "pubspec.yaml").read_text())
        self.assertIn("'0.11.2'", Path(work, "version.dart").read_text())
        self.assertEqual(release.read_version(c.release, work), ("0.11.2", 21))
        repo, tag, title, notes, files = pub.published[0]
        self.assertEqual((repo, tag, title, files),
                         ("yo/app-releases", "v0.11.2", "Demo 0.11.2", ["app-0.11.2.apk", "SHA256SUMS.txt"]))
        self.assertEqual(notes, "### Cambios\n- Arregla algo\n\nPie 0.11.2")
        remote_tags = subprocess.run(["git", "tag"], cwd=self.remote, capture_output=True, text=True).stdout
        self.assertIn("v0.11.2", remote_tags)
        log = subprocess.run(["git", "log", "-1", "--format=%B", "main"], cwd=self.remote, capture_output=True, text=True).stdout
        self.assertIn("Atalaya-Release: v0.11.2", log)

        # repetirlo (p. ej. falló la Release) no sube otra versión
        pub2 = releases.DryRun()
        rep2 = release.run_release(c, work, "patch", "", pub2, echo=False)
        self.assertTrue(rep2.resumed)
        self.assertEqual(rep2.version, "0.11.2")
        self.assertEqual(pub2.published[0][1], "v0.11.2")

    def test_three_phases_with_two_platforms(self):
        work, _ = self._repo()
        mk = lambda ext: (f'{PY} -c "import os; os.makedirs(\\"dist\\", exist_ok=True); '
                          f'open(\\"dist/app-\\"+os.environ[\\"ATALAYA_VERSION\\"]+\\".{ext}\\",\\"w\\").write(\\"x\\")"')
        c = cfg_from(RELEASE + f"""
[[release.build]]
name = "apk"
run = '{mk("apk")}'
[[release.build]]
name = "exe"
runs-on = "windows-latest"
run = '{mk("exe")}'
artifacts = ["dist/*.exe"]
""")
        t = release.plan_target(c, work, "minor")
        self.assertEqual((t.version, t.code, t.resumed), ("0.12.0", 21, False))
        got = {}
        for platform in c.release.platforms:  # cada sistema en su máquina: aquí, uno tras otro
            subprocess.run(["git", "checkout", "-q", "--", "."], cwd=work)
            rep = release.ReleaseReport(app_id="demo")
            release.write_version(c.release, work, t.version, t.code)
            files = release.build_platform(c, work, t, platform, rep)
            self.assertEqual(rep.failures, [], [r.output_tail for r in rep.failures])
            got[platform] = [f.name for f in files]
        self.assertEqual(got, {"ubuntu-latest": ["app-0.12.0.apk"], "windows-latest": ["app-0.12.0.exe"]})
        subprocess.run(["git", "checkout", "-q", "--", "."], cwd=work)
        touched = release.write_version(c.release, work, t.version, t.code)
        pub, rep = releases.DryRun(), release.ReleaseReport(app_id="demo")
        files = [Path(work, "dist", n) for names in got.values() for n in names]
        release.publish_target(c, work, t, "feat: algo", files, pub, rep, touched)
        self.assertEqual(rep.failures, [], [r.output_tail for r in rep.failures])
        self.assertEqual(pub.published[0][4], ["app-0.12.0.apk", "app-0.12.0.exe", "SHA256SUMS.txt"])
        self.assertIn("v0.12.0", subprocess.run(["git", "tag"], cwd=self.remote, capture_output=True, text=True).stdout)

    def test_publish_phase_prepares_before_after_steps(self):
        # la fase de publicación corre en otra máquina (un clon limpio): los pasos de [[release.after]] usan lo que
        # deja [[setup]] (un .venv, node_modules…), así que se prepara antes de ejecutarlos
        work, _ = self._repo()
        build = "\n[[release.build]]\nname = 'b'\nrun = 'true'\n"  # aquí no se compila: solo se publica
        c = cfg_from(RELEASE + build + f"""
[[setup]]
name = "herramientas"
run = '{PY} -c "open(\\"herramienta.txt\\",\\"w\\").write(\\"lista\\")"'
[[setup]]
name = "solo windows"
runs-on = "windows-latest"
run = '{PY} -c "import sys; sys.exit(9)"'
[[release.after]]
name = "web"
run = '{PY} -c "print(open(\\"herramienta.txt\\").read())"'
""")
        t = release.plan_target(c, work, "patch")
        clean = tempfile.mkdtemp()
        subprocess.run(["git", "clone", "-q", self.remote, clean], check=True)
        for key, value in (("user.email", "t@t"), ("user.name", "t")):
            subprocess.run(["git", "config", key, value], cwd=clean, check=True)
        touched = release.write_version(c.release, clean, t.version, t.code)
        pub, rep = releases.DryRun(), release.ReleaseReport(app_id="demo")
        release.publish_target(c, clean, t, "fix: algo", [], pub, rep, touched, echo=False)
        self.assertEqual(rep.failures, [], [r.output_tail for r in rep.failures])
        self.assertEqual([r.name for r in rep.results][-2:], ["herramientas", "web"])
        self.assertNotIn("solo windows", [r.name for r in rep.results])

        # si la preparación falla, lo de después no se ejecuta y queda como fallo (abre issue)
        bad = cfg_from(RELEASE + build + f"""
[[setup]]
name = "herramientas"
run = '{PY} -c "import sys; sys.exit(4)"'
[[release.after]]
name = "web"
run = '{PY} -c "print(1)"'
""")
        rep = release.ReleaseReport(app_id="demo")
        release.publish_target(bad, clean, release.Target(t.version, t.version, t.code, t.tag, True), "", [],
                               releases.DryRun(), rep, [], echo=False)
        self.assertEqual([(r.name, r.ok) for r in rep.results if r.name in ("herramientas", "web")],
                         [("herramientas", False)])

    def test_platforms_secrets_and_checksums(self):
        build = "\n[[release.build]]\nname = 'b'\nrun = 'true'\n"
        text = RELEASE + build + """
[[release.build]]
name = "windows"
runs-on = "windows-latest"
run = "pyinstaller app.spec"
artifacts = ["dist/*.exe"]
secrets = ["WIN_CERT_PFX"]
[[release.verify]]
name = "firma exe"
runs-on = "windows-latest"
run = "signtool verify /pa dist/app.exe"
"""
        c = cfg_from(text)
        self.assertEqual(c.release.platforms, ["ubuntu-latest", "windows-latest"])
        win = c.release.build[1]
        self.assertEqual((win.platform, win.artifacts, win.secrets), ("windows-latest", ("dist/*.exe",), ("WIN_CERT_PFX",)))
        with self.assertRaisesRegex(config.ConfigError, "macOS"):
            cfg_from(text.replace("windows-latest", "macos-latest", 1))
        with self.assertRaises(config.ConfigError):  # runs-on no vale en las comprobaciones
            cfg_from(BASE + '\n[[checks]]\nname = "tests"\nrun = "true"\nruns-on = "windows-latest"\n')
        # un paso solo recibe sus secretos, y nunca el JSON con todos
        base = {"ATALAYA_SECRETS": '{"WIN_CERT_PFX": "x", "OTRO": "y"}', "PATH": "p"}
        env = release.step_env(win, base, release.Target("1.0", "1.1", None, "v1.1", False))
        self.assertEqual((env.get("WIN_CERT_PFX"), "OTRO" in env, "ATALAYA_SECRETS" in env, env["ATALAYA_VERSION"]),
                         ("x", False, False, "1.1"))
        d = Path(tempfile.mkdtemp())
        (d / "a.exe").write_bytes(b"hola")
        sums = release.checksums([d / "a.exe"], d).read_text(encoding="utf-8")
        self.assertEqual(sums, "b221d9dbb083a7f33428d7c2a3c3198ae925614d70210e28716ccaa7cd4ddb79  a.exe\n")

    def test_pending_changes_since_last_version(self):
        work, c = self._repo()
        self.assertIsNone(release.pending_titles(c.release, work))  # sin etiqueta de la versión actual
        git = lambda *a: subprocess.run(["git", *a], cwd=work, check=True, capture_output=True)
        git("tag", "v0.11.1")
        self.assertEqual(release.pending_titles(c.release, work), [])
        for n, title in ((7, "fix(lista): corrige el orden"), (8, "feat: filtro por facción")):
            git("checkout", "-q", "-b", f"rama{n}")
            Path(work, f"f{n}.txt").write_text("x")
            git("add", ".")
            git("commit", "-qm", title)
            git("checkout", "-q", "main")
            git("merge", "--no-ff", "-q", f"rama{n}", "-m", f"Merge pull request #{n} from yo/rama{n}", "-m", title)
        titles = release.pending_titles(c.release, work)
        self.assertEqual(titles, ["fix(lista): corrige el orden", "feat: filtro por facción"])
        self.assertEqual(release.combined_bump(titles), "minor")
        self.assertEqual(release.combined_bump(["chore: x", "docs: y"]), "none")
        self.assertEqual(release.combined_bump(["fix: a", "feat!: b"]), "major")
        build = "\n[[release.build]]\nname = 'b'\nrun = 'true'\n"
        with self.assertRaisesRegex(config.ConfigError, "mode"):
            cfg_from(RELEASE.replace("[release]\n", "[release]\nmode = 'a veces'\n", 1) + build)
        self.assertEqual(cfg_from(RELEASE.replace("[release]\n", "[release]\nmode = 'manual'\n", 1) + build)
                         .release.mode, "manual")

    def test_wrong_certificate_publishes_nothing(self):
        import dataclasses
        work, c = self._repo()
        c = dataclasses.replace(c, release=dataclasses.replace(c.release, apk_cert_sha256="a" * 64))
        orig = release.apk_cert_sha256
        try:
            release.apk_cert_sha256 = lambda apk: ("b" * 64, "")
            pub = releases.DryRun()
            rep = release.run_release(c, work, "patch", "", pub, echo=False)
            self.assertEqual([r.name for r in rep.failures], ["firma"])
            self.assertEqual(pub.published, [])
            self.assertIn("version: 0.11.1+20", Path(work, "pubspec.yaml").read_text())  # restaurado
            release.apk_cert_sha256 = lambda apk: ("a" * 64, "")
            rep = release.run_release(c, work, "patch", "", releases.DryRun(), echo=False)
            self.assertEqual(rep.failures, [])
            # la firma en verde queda en el informe, para cerrar la issue de un fallo anterior
            self.assertIn(("release:firma", True), [(r.key, r.ok) for r in rep.results])
        finally:
            release.apk_cert_sha256 = orig
        with self.assertRaisesRegex(config.ConfigError, "apk_cert_sha256"):
            cfg_from(RELEASE.replace("[release]\n", "[release]\napk_cert_sha256 = 'no-es-un-hash'\n", 1)
                     + "\n[[release.build]]\nname = 'b'\nrun = 'true'\n")

    def test_apksigner_output_formats(self):
        from unittest import mock
        digest = "c" * 64
        outputs = {"clasico": f"Signer #1 certificate DN: CN=x\nSigner #1 certificate SHA-256 digest: {digest}\n",
                   "por sdk": f"Signer (minSdkVersion=24, maxSdkVersion=2147483647) certificate SHA-256 digest: "
                              f"{digest}\n"}
        with mock.patch.object(release, "find_apksigner", return_value="/sdk/build-tools/36.1.0/apksigner"):
            for name, text in outputs.items():
                with self.subTest(name), mock.patch.object(release.subprocess, "run",
                                                           return_value=mock.Mock(returncode=0, stdout=text, stderr="")):
                    self.assertEqual(release.apk_cert_sha256(Path("a.apk")), (digest, ""))
            with mock.patch.object(release.subprocess, "run",
                                   return_value=mock.Mock(returncode=0, stdout="Verifies\n", stderr="")):
                got, err = release.apk_cert_sha256(Path("a.apk"))
                self.assertEqual(got, "")
                self.assertIn("36.1.0/apksigner", err)
                self.assertIn("Verifies", err)

    def test_apksigner_picks_newest_build_tools(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as sdk:
            for v in ("9.0.0", "35.0.0", "36.1.0", "36.0.0-rc1"):
                Path(sdk, "build-tools", v, "lib").mkdir(parents=True)
                Path(sdk, "build-tools", v, "apksigner").write_text("")
                Path(sdk, "build-tools", v, "lib", "apksigner.jar").write_text("")
            with mock.patch.dict(os.environ, {"ANDROID_HOME": sdk}), \
                    mock.patch("shutil.which", return_value=None):
                self.assertEqual(Path(release.find_apksigner()).parent.name, "36.1.0")

    def test_skips_versions_already_tagged(self):
        work, c = self._repo()
        # alguien publicó la 0.11.2 a mano en otro commit
        subprocess.run("git tag -a v0.11.2 -m mano HEAD~1 && git push -q origin v0.11.2 && git tag -d v0.11.2",
                       shell=True, cwd=work, check=True, capture_output=True)
        pub = releases.DryRun()
        rep = release.run_release(c, work, "patch", "", pub, echo=False)
        self.assertEqual(rep.failures, [], [r.output_tail for r in rep.failures])
        self.assertEqual(rep.version, "0.11.3")
        self.assertEqual(pub.published[0][1], "v0.11.3")

    def test_failed_build_restores_files(self):
        work, c = self._repo(build_ok=False)
        rep = release.run_release(c, work, "minor", "", releases.DryRun(), echo=False)
        self.assertEqual(len(rep.failures), 1)
        self.assertIn("version: 0.11.1+20", Path(work, "pubspec.yaml").read_text())
        st = subprocess.run(["git", "status", "--porcelain"], cwd=work, capture_output=True, text=True).stdout
        self.assertEqual(st.strip(), "")

    def test_publicar_resumes_a_version_left_without_its_release(self):
        # la versión sube el commit y la etiqueta, y falla al crear la Release (token caducado, repo de versiones
        # caído…). «Publicar» otra vez, sin cambios nuevos, tiene que retomar ESA versión, no decir «nada que publicar»
        from atalaya import cli
        work, c = self._repo()

        class Caido:
            def publish(self, *a):
                raise releases.PublishError("503")
        rep = release.run_release(c, work, "patch", "", Caido(), echo=False)
        self.assertEqual([r.name for r in rep.failures], ["publicar la release"])
        self.assertIn("v0.11.2", subprocess.run(["git", "tag"], cwd=work, capture_output=True, text=True).stdout)
        self.assertEqual(release.half_done(c, work), ("v0.11.2", []))
        self.addCleanup(setattr, releases, "is_published", releases.is_published)
        self.addCleanup(os.environ.pop, "ATALAYA_RELEASE_NOTES", None)
        os.environ.pop("ATALAYA_RELEASE_NOTES", None)
        releases.is_published = lambda repo, tag, env: False
        kind, _ = cli._kind_and_notes(c, work, "auto")
        self.assertEqual(kind, "patch")
        target = release.plan_target(c, work, kind)
        self.assertEqual((target.version, target.resumed), ("0.11.2", True))
        # ya publicada: no hay nada que hacer
        releases.is_published = lambda repo, tag, env: True
        self.assertEqual(cli._kind_and_notes(c, work, "auto"), (None, ""))

    def test_dry_run_pushes_nothing(self):
        work, c = self._repo()
        pub = releases.DryRun()
        rep = release.run_release(c, work, "patch", "", pub, push=False, echo=False)
        self.assertEqual(rep.failures, [])
        self.assertEqual(pub.published, [])
        self.assertIn("0.11.1+20", Path(work, "pubspec.yaml").read_text())
        self.assertNotIn("v0.11.2", subprocess.run(["git", "tag"], cwd=self.remote, capture_output=True, text=True).stdout)

    def test_mismatched_versions_fail(self):
        work, c = self._repo()
        Path(work, "version.dart").write_text("const appVersion = '0.9.0';\n")
        rep = release.run_release(c, work, "patch", "", releases.DryRun(), echo=False)
        self.assertEqual(rep.failures[0].name, "versión")


class TokenTests(unittest.TestCase):
    def test_expiration_warnings(self):
        from atalaya import tokens
        now = 1_800_000_000
        self.assertEqual(tokens.parse_expiration("2027-01-15 10:00:00 UTC"), 1800007200.0)
        self.assertIsNotNone(tokens.parse_expiration("2027-01-15 10:00:00 +0100"))
        n = notify.Null()
        day = 86400
        for left, sent in ((40, 0), (20, 0), (14, 1), (-2, 1)):
            n.sent.clear()
            out = tokens.check({"T": "x", "vacio": ""}, "App", n, now=now, lookup=lambda t: now + left * day + 60)
            self.assertEqual(len(out), 0 if left > 30 else 1)
            self.assertEqual(len(n.sent), sent)
        self.assertIn("ha caducado", out[0])


class HttpRetryTests(unittest.TestCase):
    """providers.http_json contra un servidor local que responde lo que se le pide, en orden."""

    def serve(self, *codes):
        import http.server
        import threading
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                seen.append(self.command)
                code = codes[min(len(seen), len(codes)) - 1]
                body = b'{"ok": true}' if code < 300 else b'{"message": "x"}'
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = handle_one

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}", seen

    def req(self, url, method="GET"):
        import urllib.request
        return urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None)

    def test_retries_5xx_then_ok(self):
        url, seen = self.serve(502, 200)
        self.assertEqual(providers.http_json(self.req(url), "t", waits=(0, 0)), {"ok": True})
        self.assertEqual(len(seen), 2)

    def test_no_retry_on_404_or_post_5xx(self):
        url, seen = self.serve(404)
        with self.assertRaises(providers.ProviderError):
            providers.http_json(self.req(url), "t", waits=(0, 0))
        self.assertEqual(len(seen), 1)
        url, seen = self.serve(503)
        with self.assertRaises(providers.ProviderError):
            providers.http_json(self.req(url, "POST"), "t", waits=(0, 0))
        self.assertEqual(len(seen), 1)

    def test_network_error_is_provider_error(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()  # nadie escucha en ese puerto
        with self.assertRaises(providers.ProviderError):
            providers.http_json(self.req(f"http://127.0.0.1:{port}"), "t", waits=(0,))

WEB_BUILD = (f'{PY} -c "import os; os.makedirs(\\"web/js\\", exist_ok=True); '
             f'open(\\"web/index.html\\",\\"w\\").write(os.environ.get(\\"ATALAYA_VERSION\\",\\"local\\")); '
             f'open(\\"web/js/app.js\\",\\"w\\").write(\\"1\\")"')


class PagesTests(unittest.TestCase):
    setUp = RunnerTests.setUp

    def _bare(self) -> str:
        remote = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
        return remote

    def _site(self, text: str = "<h1>hola</h1>") -> Path:
        site = Path(tempfile.mkdtemp())
        (site / "js").mkdir()
        (site / "index.html").write_text(text, encoding="utf-8")
        (site / "js" / "app.js").write_text("1", encoding="utf-8")
        return site

    def _git(self, remote: str, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=remote, capture_output=True, text=True, check=True).stdout

    def _use_remote(self, remote: str) -> None:
        from atalaya import pages
        original = pages.remote_url
        pages.remote_url = lambda repo: remote
        self.addCleanup(setattr, pages, "remote_url", original)

    def test_publishes_only_what_changes_and_keeps_one_commit(self):
        import json
        from atalaya import pages
        remote = self._bare()
        first = pages.publish_site(self._site(), "Yo/app-releases", "gh-pages", "1.0.0", remote=remote)
        self.assertTrue(first.published)
        self.assertEqual(first.url, "https://yo.github.io/app-releases/")
        self.assertEqual(self._git(remote, "ls-tree", "-r", "--name-only", "gh-pages").split(),
                         [".nojekyll", "atalaya-web.json", "index.html", "js/app.js"])
        stamp = json.loads(self._git(remote, "show", "gh-pages:atalaya-web.json"))
        self.assertEqual(stamp, {"version": "1.0.0", "fingerprint": pages.fingerprint(self._site())})

        again = pages.publish_site(self._site(), "Yo/app-releases", "gh-pages", "1.0.0", remote=remote)
        self.assertFalse(again.published)
        self.assertIn("ya está publicada", again.text)
        dry = pages.publish_site(self._site("<h1>otra</h1>"), "Yo/app-releases", "gh-pages", "1.0.1", remote=remote,
                                 dry_run=True)
        self.assertFalse(dry.published)
        self.assertEqual(self._git(remote, "show", "gh-pages:index.html"), "<h1>hola</h1>")

        changed = pages.publish_site(self._site("<h1>otra</h1>"), "Yo/app-releases", "gh-pages", "1.0.1", remote=remote)
        self.assertTrue(changed.published)
        self.assertEqual(self._git(remote, "show", "gh-pages:index.html"), "<h1>otra</h1>")
        self.assertEqual(self._git(remote, "rev-list", "--count", "gh-pages").strip(), "1")  # sin historial

    def test_never_overwrites_a_branch_it_did_not_publish(self):
        from atalaya import pages
        work = RunnerTests._git_repo(self)  # self.remote: un repo con main, que no lleva el sello
        with self.assertRaisesRegex(pages.PagesError, "no la publicó Atalaya"):
            pages.publish_site(self._site(), "yo/app", "main", "1.0.0", remote=self.remote)
        self.assertEqual(self._git(self.remote, "ls-tree", "-r", "--name-only", "main").split(), ["datos.json"])
        with self.assertRaisesRegex(pages.PagesError, "index.html"):
            pages.publish_site(Path(tempfile.mkdtemp()), "yo/app", "gh-pages", "1.0.0", remote=self.remote)
        self.assertTrue(Path(work).exists())

    def test_config_and_token(self):
        from atalaya import pages
        both = BASE.replace('provider = "none"', 'provider = "github"\ncode = "yo/app"\nreleases = "yo/app-releases"')
        c = cfg_from(both + '\n[pages]\ndir = "./dist/"\nbuild = "npm run build"\n')
        self.assertEqual((c.pages.dir, c.pages.branch, pages.target_repo(c)), ("dist", "gh-pages", "yo/app-releases"))
        env = {"ATALAYA_PUBLISH_TOKEN": "pub", "GITHUB_TOKEN": "ci"}
        self.assertEqual(pages.token_for(c, env), "pub")
        own = cfg_from(both.replace('releases = "yo/app-releases"', "") + '\n[pages]\ndir = "dist"\n')
        self.assertEqual((pages.target_repo(own), pages.token_for(own, env)), ("yo/app", "ci"))
        for bad in ('dir = ".."', 'dir = "."', 'dir = "/srv/web"', 'dir = "dist"\nrama = "x"',
                    'dir = "dist"\nbranch = "main"\nrepo = "yo/app"'):
            with self.assertRaises(config.ConfigError, msg=bad):
                cfg_from(both + "\n[pages]\n" + bad + "\n")
        self.assertIsNone(cfg_from(both).pages)

    def test_bundle_keeps_hidden_files_and_rejects_paths_outside(self):
        import zipfile
        from atalaya import pages
        site = self._site()
        (site / ".well-known").mkdir()
        (site / ".well-known" / "assetlinks.json").write_text("[]")
        bundle = pages.pack(site, Path(tempfile.mkdtemp()) / pages.BUNDLE)
        out = pages.unpack(bundle)
        self.assertEqual(pages.fingerprint(out), pages.fingerprint(site))
        self.assertTrue((out / ".well-known" / "assetlinks.json").is_file())
        evil = Path(tempfile.mkdtemp()) / pages.BUNDLE
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("../fuera.txt", "x")
        with self.assertRaises(pages.PagesError):
            pages.unpack(evil)

    def test_release_builds_and_publishes_the_site(self):
        work, _ = ReleaseTests._repo(self)
        site_remote = self._bare()
        self._use_remote(site_remote)
        c = cfg_from(RELEASE + f"""
[[release.build]]
name = "b"
run = '{PY} -c "import os; os.makedirs(\\"dist\\", exist_ok=True); open(\\"dist/app.apk\\",\\"w\\").write(\\"apk\\")"'
[pages]
dir = "web"
build = '{WEB_BUILD}'
""")
        pub = releases.DryRun()
        rep = release.run_release(c, work, "patch", "feat: web", pub, echo=False)
        self.assertEqual(rep.failures, [], [r.output_tail for r in rep.failures])
        self.assertEqual([r.name for r in rep.results],
                         ["b", "compilar la web", "subir la versión", "etiqueta", "publicar la release", "publicar la web"])
        self.assertEqual(rep.web, "https://yo.github.io/app-releases/")
        self.assertEqual(pub.published[0][4], ["app.apk", "SHA256SUMS.txt"])  # el paquete de la web no va a la Release
        self.assertEqual(self._git(site_remote, "show", "gh-pages:index.html"), "0.11.2")

    def test_missing_site_stops_before_the_version_is_committed(self):
        work, _ = ReleaseTests._repo(self)
        self._use_remote(self._bare())
        c = cfg_from(RELEASE.replace('artifacts = ["dist/*.apk"]\n', "") + "\n[pages]\ndir = 'no-existe'\n")
        pub = releases.DryRun()
        rep = release.run_release(c, work, "patch", "feat: web", pub, echo=False)
        self.assertEqual([(r.name, r.ok) for r in rep.results], [("compilar la web", False)])
        self.assertEqual(pub.published, [])
        self.assertIn("version: 0.11.1+20", Path(work, "pubspec.yaml").read_text())
        self.assertNotIn("v0.11.2", self._git(self.remote, "tag"))

    def test_ci_phases_carry_the_site_in_a_bundle(self):
        from atalaya import cli, pages
        work, _ = ReleaseTests._repo(self)
        site_remote = self._bare()
        self._use_remote(site_remote)
        text = RELEASE.replace('releases = "yo/app-releases"\n', "").replace('artifacts = ["dist/*.apk"]\n', "")
        Path(work, "atalaya.toml").write_text(text + f"""
[pages]
dir = "web"
repo = "yo/web"
build = '{WEB_BUILD}'
""", encoding="utf-8")
        subprocess.run("git add atalaya.toml && git commit -qm config && git push -q origin main", shell=True,
                       cwd=work, check=True)
        out = Path(tempfile.mkdtemp())
        common = ["--config", str(Path(work, "atalaya.toml")), "--previous", "0.11.1", "--version", "0.11.2",
                  "--code", "21", "--tag", "v0.11.2"]
        self.assertEqual(cli.main(["release-build", *common, "--platform", "ubuntu-latest", "--out", str(out)]), 0)
        self.assertEqual([p.name for p in out.iterdir()], [pages.BUNDLE])
        subprocess.run(["git", "checkout", "-q", "--", "."], cwd=work, check=True)  # la publicación: otro clon limpio
        self.assertEqual(cli.main(["release-publish", *common, "--files", str(out)]), 0)
        self.assertEqual(self._git(site_remote, "show", "gh-pages:index.html"), "0.11.2")
        self.assertIn("v0.11.2", self._git(self.remote, "tag"))

        # «atalaya pages» a mano: lo publicado ya es esto → no sube nada
        before = self._git(site_remote, "rev-parse", "gh-pages")
        self.assertEqual(cli.main(["pages", "--no-build", "--config", str(Path(work, "atalaya.toml"))]), 0)
        self.assertEqual(self._git(site_remote, "rev-parse", "gh-pages"), before)


OSV_REPORT = {"results": [{"source": {"path": "/repo/app/package-lock.json", "type": "lockfile"}, "packages": [
    {"package": {"name": "lodash", "version": "4.17.20", "ecosystem": "npm"},
     "vulnerabilities": [{"id": "GHSA-35jh-r3h4-6jhm", "summary": "Command Injection in lodash",
                          "affected": [{"package": {"name": "lodash"},
                                        "ranges": [{"events": [{"introduced": "0"}, {"fixed": "4.17.21"}]}]}]}],
     "groups": [{"ids": ["GHSA-35jh-r3h4-6jhm"], "aliases": ["CVE-2021-23337"], "max_severity": "7.2"}]},
    {"package": {"name": "vite", "version": "5.0.0", "ecosystem": "npm"},
     "vulnerabilities": [{"id": "GHSA-aaaa", "database_specific": {"severity": "MODERATE"}}, {"id": "GHSA-bbbb"}],
     "groups": [{"ids": ["GHSA-aaaa"], "max_severity": ""}, {"ids": ["GHSA-bbbb"]}]}]}]}


class AuditTests(unittest.TestCase):
    def test_threshold_decides_what_fails(self):
        from atalaya import audit
        found = audit.parse(OSV_REPORT, "/repo")
        self.assertEqual([(f["package"], f["level"], f["fixed"], f["source"]) for f in found],
                         [("lodash", "high", "4.17.21", "app/package-lock.json"),
                          ("vite", "medium", "", "app/package-lock.json"), ("vite", "", "", "app/package-lock.json")])
        ok, text = audit.summarize(found, "high")
        self.assertFalse(ok)
        self.assertIn("1 vulnerabilidad de gravedad alta o mayor", text)
        self.assertIn("lodash 4.17.20 (npm) · GHSA-35jh-r3h4-6jhm · 7.2 alta · arreglada en 4.17.21", text)
        self.assertIn("(2 de menor gravedad o sin puntuar, que no cuentan)", text)
        self.assertTrue(audit.summarize(found, "critical")[0])
        self.assertEqual(audit.summarize(found, "medium")[1].count("\n- "), 2)
        # una aceptada (por su id o por un alias) deja de contar
        self.assertTrue(audit.summarize(found, "high", ("cve-2021-23337",))[0])

    def test_config(self):
        self.assertEqual(cfg_from(BASE).audit.vulnerabilities, "high")
        c = cfg_from(BASE + '\n[audit]\nvulnerabilities = "critical"\nignore = ["GHSA-x"]\n')
        self.assertEqual((c.audit.vulnerabilities, c.audit.ignore), ("critical", ("GHSA-x",)))
        off = cfg_from(BASE + "\n[audit]\nvulnerabilities = false\n")
        self.assertEqual(off.audit.vulnerabilities, "off")
        with self.assertRaises(config.ConfigError):
            cfg_from(BASE + '\n[audit]\nvulnerabilities = "todas"\n')
        # apagada, su issue se cierra como la de un paso retirado
        self.assertIn("audit:vulnerabilidades", issues.known_keys(cfg_from(BASE)))
        self.assertNotIn("audit:vulnerabilidades", issues.known_keys(off))

    def test_run_never_breaks_the_check_by_itself(self):
        import json as _json
        from atalaya import audit
        calls = []

        def fake(code, out):
            def run(cmd, **kw):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, code, out, "")
            return run
        self.addCleanup(setattr, audit.subprocess, "run", audit.subprocess.run)
        cfg = cfg_from(BASE)
        audit.subprocess.run = fake(1, "aviso previo\n" + _json.dumps(OSV_REPORT))
        bad = audit.run(cfg, ".", tool="osv-scanner")
        self.assertEqual((bad.key, bad.ok, bad.label), ("audit:vulnerabilidades", False, "auditoría · vulnerabilidades"))
        self.assertEqual(calls[0][:4], ["osv-scanner", "scan", "source", "--recursive"])
        audit.subprocess.run = fake(128, "")            # sin dependencias: pasa
        self.assertTrue(audit.run(cfg, ".", tool="osv-scanner").ok)
        audit.subprocess.run = fake(127, "error raro")  # el escáner falla: se salta, no es un fallo de la app
        self.assertIsNone(audit.run(cfg, ".", tool="osv-scanner"))
        self.assertIsNone(audit.run(cfg_from(BASE + '\n[audit]\nvulnerabilities = "off"\n'), ".", tool="x"))


class PublishWithoutTokenTests(unittest.TestCase):
    """Publicar en el repo de versiones con su clave de despliegue: se sube una rama y el workflow de ese repo crea
    la Release. Aquí el repo de versiones es un repo local y su workflow, un hilo que hace lo mismo."""

    def publisher(self, remote: str, **kw) -> "releases.PushReleases":
        import contextlib
        pub = releases.PushReleases("clave", **kw)
        pub.remote = lambda repo: remote
        pub.session = lambda: contextlib.nullcontext(dict(os.environ))
        pub.published = lambda repo, tag, names: f"https://github.com/{repo}/releases/tag/{tag}"
        return pub

    def test_pushes_files_and_waits_for_the_release(self):
        import json as _json
        import threading
        import time as _t
        remote = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
        files = Path(tempfile.mkdtemp())
        (files / "app-1.2.0.apk").write_bytes(b"apk")
        (files / "SHA256SUMS.txt").write_text("x  app-1.2.0.apk\n")
        seen = {}

        def workflow():  # lo que hace «Atalaya publicar» en el repo de versiones: lee la rama y la borra
            git = lambda *a: subprocess.run(["git", *a], cwd=remote, capture_output=True, text=True, encoding="utf-8")
            for _ in range(200):
                if git("rev-parse", "-q", "--verify", "refs/heads/atalaya-publicar").returncode == 0:
                    break
                _t.sleep(0.05)
            seen["json"] = _json.loads(git("show", "atalaya-publicar:release.json").stdout)
            seen["files"] = git("ls-tree", "-r", "--name-only", "atalaya-publicar").stdout.split()
            git("update-ref", "-d", "refs/heads/atalaya-publicar")

        thread = threading.Thread(target=workflow)
        thread.start()
        url = self.publisher(remote, poll=0.1).publish("yo/app-releases", "v1.2.0", "App 1.2.0", "### Arreglos\n- Algo",
                                                       [files / "app-1.2.0.apk", files / "SHA256SUMS.txt"])
        thread.join()
        self.assertEqual(url, "https://github.com/yo/app-releases/releases/tag/v1.2.0")
        self.assertEqual(seen["json"], {"tag": "v1.2.0", "title": "App 1.2.0", "notes": "### Arreglos\n- Algo",
                                        "files": ["app-1.2.0.apk", "SHA256SUMS.txt"]})
        # la rama lleva su propio workflow: GitHub ejecuta el del commit que se sube, no el de main
        self.assertEqual(seen["files"], [".github/workflows/atalaya-publicar.yml", "ficheros/SHA256SUMS.txt",
                                         "ficheros/app-1.2.0.apk", "release.json"])

    def test_says_where_to_look_when_nobody_publishes(self):
        remote = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
        with self.assertRaisesRegex(releases.PublishError, "Atalaya publicar"):
            self.publisher(remote, timeout=1, poll=0.2).publish("yo/app-releases", "v1", "t", "n", [])

    def test_each_repo_gets_the_right_credentials(self):
        env = {"GITHUB_REPOSITORY": "Yo/app", "GITHUB_TOKEN": "ci", "ATALAYA_PUBLISH_TOKEN": "pat",
               "ATALAYA_PUBLISH_KEY": "clave"}
        auto = releases.Auto(env)
        self.assertIsInstance(auto.pick("yo/app-releases"), releases.PushReleases)   # otro repo: la clave
        own = auto.pick("yo/app")                                                    # el propio: el token de la CI
        self.assertEqual((type(own), own._token), (releases.GitHubReleases, "ci"))
        del env["ATALAYA_PUBLISH_KEY"]
        legacy = releases.Auto(env).pick("yo/app-releases")                          # sin clave: el token de siempre
        self.assertEqual((type(legacy), legacy._token), (releases.GitHubReleases, "pat"))

    def test_key_file_is_unix_and_temporary(self):
        from atalaya import ssh
        # (textos de mentira que no tienen forma de clave: este fichero se copia al repo público atalaya-ci)
        with ssh.deploy_key("-----BEGIN-----\r\nabc\r\n-----END-----\r\n", {}, hosts="github.com huella\n") as env:
            path = Path(env["GIT_SSH_COMMAND"].split('"')[1])
            self.assertEqual(path.read_bytes(), b"-----BEGIN-----\nabc\n-----END-----\n")
            self.assertIn("StrictHostKeyChecking=yes", env["GIT_SSH_COMMAND"])
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
