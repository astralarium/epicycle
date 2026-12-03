"""The installed epicycle command (packaging/epicycle_bootstrap.py) and its packages.

The fixture kit is a git repository whose bin/epicycle is a stub printing the kit's lib/release
and its arguments, tagged v0.9.0 and v0.10.0 (as strings, v0.10.0 sorts first), served by a local
bare remote and by file:// archives. The package tests build in a throwaway repository tagged as
a release and install into fresh virtual environments, offline: they need build, setuptools and
setuptools-scm in the Python running the tests, and skip without them.
"""

import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from test_epicycle import ENV, FIXTURES, ROOT, git, run

BOOTSTRAP = ROOT / "packaging" / "epicycle_bootstrap.py"
STUB = FIXTURES / "bootstrap" / "epicycle"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
# The kit files the packages build from.
PACKAGE_FILES = ("pyproject.toml", "MANIFEST.in", "packaging", "README.md", "LICENSE")
# Distribution -> the oldest version the build-system tables require; None for any.
BUILD_TOOLS = {"build": None, "setuptools": 77, "setuptools-scm": 8}


def missing_build_tools():
    """The build tools this Python lacks, as `name>=version`."""
    missing = []
    for name, major in BUILD_TOOLS.items():
        try:
            found = int(importlib.metadata.version(name).split(".")[0])
        except (importlib.metadata.PackageNotFoundError, ValueError):
            found = None
        if found is None or (major and found < major):
            missing.append(f"{name}>={major}" if major else name)
    return missing


def setUpModule():
    global TMP, REMOTE, ARCHIVES, COMMITS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-bootstrap-test."))
    kit = TMP / "kit"
    run("git", "init", "-q", "-b", "main", kit, cwd=TMP)
    (kit / "bin").mkdir()
    (kit / "lib").mkdir()
    shutil.copy2(STUB, kit / "bin" / "epicycle")
    ARCHIVES = TMP / "archives"
    ARCHIVES.mkdir()
    COMMITS = {}
    for version in ("v0.9.0", "v0.10.0"):
        (kit / "lib" / "release").write_text(f"{version}\n")
        git("add", "-A", cwd=kit)
        git("commit", "-qm", f"feat: kit {version}", cwd=kit)
        git("tag", "-a", version, "-m", f"Release {version}", cwd=kit)
        commit = COMMITS[version] = git("rev-parse", "HEAD", cwd=kit)
        git("archive", "--format=tar.gz", f"--prefix=epicycle-{commit}/", "-o",
            ARCHIVES / f"{commit}.tar.gz", commit, cwd=kit)
    REMOTE = TMP / "remote.git"
    run("git", "clone", "-q", "--bare", kit, REMOTE, cwd=TMP)


def tearDownModule():
    shutil.rmtree(TMP)


def consumer(parent):
    """A checkout holding a pinned copy whose bin/epicycle is the stub, its release `pinned`."""
    path = parent / "consumer"
    path.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main", path, cwd=path)
    for directory in ("bin", "lib"):
        (path / ".epicycle" / directory).mkdir(parents=True)
    shutil.copy2(STUB, path / ".epicycle" / "bin" / "epicycle")
    (path / ".epicycle" / "lib" / "release").write_text("pinned\n")
    (path / "src").mkdir()
    return path


class BootstrapTest(unittest.TestCase):
    """A temporary directory per test, served the fixture kit's releases."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(REMOTE),
                        EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz")
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def epicycle(self, *args, cwd):
        return run(sys.executable, BOOTSTRAP, *args, cwd=cwd, env=self.env).stdout

    def test_the_epicycle_command_inside_a_consumer_runs_the_consumers_pinned_copy_with_its_arguments(self):
        project = consumer(self.dir)
        self.assertEqual(self.epicycle("check", "--from", "a b", cwd=project / "src"), "pinned check --from a b\n")

    def test_the_epicycle_command_outside_a_consumer_runs_the_newest_tags_command_from_a_local_kit_remote(self):
        self.assertEqual(self.epicycle("install", "1.0.0", cwd=self.outside), "v0.10.0 install 1.0.0\n")
        # The archive is cached: a second run reads the remote's tags alone.
        self.env["EPICYCLE_ARCHIVE"] = f"file://{self.dir}/absent/{{commit}}.tar.gz"
        self.assertEqual(self.epicycle("check", cwd=self.outside), "v0.10.0 check\n")

    def test_the_epicycle_command_caches_a_download_only_once_it_reads_as_the_commits_archive(self):
        newest = COMMITS["v0.10.0"]
        served = self.dir / "served"
        served.mkdir()
        self.env["EPICYCLE_ARCHIVE"] = f"file://{served}/{{commit}}.tar.gz"
        cached = self.dir / "cache" / f"{newest}.tar.gz"
        for name, content in (("a web page", b"<html>portal</html>"),
                              ("another commit's archive", (ARCHIVES / f"{COMMITS['v0.9.0']}.tar.gz").read_bytes())):
            with self.subTest(served=name):
                (served / f"{newest}.tar.gz").write_bytes(content)
                result = run(sys.executable, BOOTSTRAP, "check", cwd=self.outside, env=self.env, check=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertRegex(result.stderr, r"^epicycle: archive (of|for) ")
                self.assertFalse(cached.exists())
        shutil.copy(ARCHIVES / f"{newest}.tar.gz", served)
        self.assertEqual(self.epicycle("check", cwd=self.outside), "v0.10.0 check\n")
        self.assertTrue(cached.is_file())

    def test_the_epicycle_command_downloads_again_over_a_cached_archive_that_fails_to_read(self):
        newest = COMMITS["v0.10.0"]
        cached = self.dir / "cache" / f"{newest}.tar.gz"
        cached.parent.mkdir()
        cached.write_bytes(b"<html>portal</html>")
        self.assertEqual(self.epicycle("check", cwd=self.outside), "v0.10.0 check\n")
        self.assertEqual(cached.read_bytes(), (ARCHIVES / f"{newest}.tar.gz").read_bytes())

    def test_the_epicycle_command_names_a_pinned_copy_it_cannot_run_without_a_traceback(self):
        project = consumer(self.dir)
        (project / ".epicycle" / "bin" / "epicycle").chmod(0o644)
        result = run(sys.executable, BOOTSTRAP, "check", cwd=project, env=self.env, check=False)
        self.assertEqual(result.returncode, 1)
        pinned = project.resolve() / ".epicycle" / "bin" / "epicycle"
        self.assertEqual(result.stderr, f"epicycle: cannot run {pinned}: Permission denied\n")

    def test_the_epicycle_command_with_kit_runs_that_releases_command_inside_a_consumer_too(self):
        project = consumer(self.dir)
        self.assertEqual(self.epicycle("--kit", "0.9.0", "check", cwd=project), "v0.9.0 check\n")
        self.assertEqual(self.epicycle("--kit=v0.10.0", "check", cwd=self.outside), "v0.10.0 check\n")

    def test_the_epicycle_command_runs_clone_and_convert_from_the_newest_kit_inside_a_consumer_too(self):
        project = consumer(self.dir)
        self.assertEqual(self.epicycle("clone", "url", cwd=project), "v0.10.0 clone url\n")
        self.assertEqual(self.epicycle("convert", cwd=project), "v0.10.0 convert\n")


@unittest.skipIf(missing_build_tools(), "python -m build --no-isolation needs, in this Python: "
                 + ", ".join(missing_build_tools()))
class PackageTest(unittest.TestCase):
    """Both packages built once, as the release workflow builds them, from a throwaway repository
    tagged VERSION."""

    VERSION = "1.2.3"

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(dir=TMP))
        cls.tag = f"v{cls.VERSION}"
        cls.source = cls.dir / "source"
        run("git", "init", "-q", "-b", "main", cls.source, cwd=cls.dir)
        for name in PACKAGE_FILES:
            if (ROOT / name).is_dir():
                shutil.copytree(ROOT / name, cls.source / name, symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(ROOT / name, cls.source / name)
        git("add", "-A", cwd=cls.source)
        git("commit", "-qm", "feat: packages", cwd=cls.source)
        git("tag", "-a", cls.tag, "-m", f"Release {cls.tag}", cwd=cls.source)
        workflow = WORKFLOW.read_text()
        cls.trigger = re.search(r"tags:\s*\n\s*- \"([^\"]+)\"", workflow).group(1)
        cls.builds = re.findall(r"- run: python -m build(.*)", workflow)
        for arguments in cls.builds:
            run(sys.executable, "-m", "build", *arguments.split(), cwd=cls.source)
        cls.dists = cls.source / "dist"
        cls.venvs = 0

    def venv(self, *requirements):
        """A fresh virtual environment with requirements installed from the built packages alone."""
        type(self).venvs += 1
        path = self.dir / f"venv-{self.venvs}"
        run(sys.executable, "-m", "venv", path, cwd=self.dir)
        links = [arg for d in sorted(self.dists.iterdir()) for arg in ("--find-links", d)]
        run(path / "bin" / "python", "-m", "pip", "install", "-q", "--disable-pip-version-check",
            "--no-index", *links, *requirements, cwd=self.dir)
        return path

    def installed(self, venv, name):
        return run(venv / "bin" / "python", "-c", f"import importlib.metadata as m; print(m.version({name!r}))",
                   cwd=self.dir).stdout.strip()

    def test_the_package_builds_with_python_m_build_and_installs_into_a_fresh_virtual_environment(self):
        venv = self.venv("epicycle")
        self.assertEqual(self.installed(venv, "epicycle"), self.VERSION)
        project = consumer(self.dir / "package")
        result = run(venv / "bin" / "epicycle", "check", cwd=project, env=ENV)
        self.assertEqual(result.stdout, "pinned check\n")

    def test_the_ecy_command_runs_the_same_as_the_epicycle_command(self):
        venv = self.venv("epicycle")
        env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(REMOTE),
                   EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz")
        outside = self.dir / "ecy-outside"
        outside.mkdir()
        project = consumer(self.dir / "ecy")
        for cwd, expected in ((project, "pinned check -v\n"), (outside, "v0.10.0 check -v\n")):
            for command in ("epicycle", "ecy"):
                with self.subTest(command=command, cwd=cwd.name):
                    self.assertEqual(run(venv / "bin" / command, "check", "-v", cwd=cwd, env=env).stdout, expected)

    def test_the_ecy_companion_package_installs_the_epicycle_package_at_its_own_version(self):
        venv = self.venv("ecy")
        self.assertEqual(self.installed(venv, "ecy"), self.VERSION)
        self.assertEqual(self.installed(venv, "epicycle"), self.VERSION)
        requires = run(venv / "bin" / "python", "-c", "import importlib.metadata as m; print(*m.requires('ecy'))",
                       cwd=self.dir).stdout.strip()
        self.assertEqual(requires, f"epicycle=={self.VERSION}")
        project = consumer(self.dir / "companion")
        self.assertEqual(run(venv / "bin" / "ecy", "check", cwd=project, env=ENV).stdout, "pinned check\n")

    def test_both_packages_build_at_the_version_of_the_tag_the_release_workflow_runs_for(self):
        self.assertTrue(re.fullmatch(self.trigger.replace(".", r"\."), self.tag), self.trigger)
        self.assertEqual(len(self.builds), 2, self.builds)
        built = sorted(p.name for p in self.dists.rglob("*") if p.is_file())
        self.assertEqual(built, sorted(f"{name}-{self.VERSION}{suffix}" for name in ("ecy", "epicycle")
                                       for suffix in ("-py3-none-any.whl", ".tar.gz")))

    def test_each_sdist_holds_its_packages_files_alone(self):
        expected = {
            "epicycle": ["LICENSE", "PKG-INFO", "README.md", "packaging/epicycle_bootstrap.py", "pyproject.toml",
                         "setup.cfg"],
            "ecy": ["LICENSE", "PKG-INFO", "README.md", "pyproject.toml", "setup.cfg", "setup.py"],
        }
        for name, files in expected.items():
            with self.subTest(sdist=name), \
                    tarfile.open(self.dists / name / f"{name}-{self.VERSION}.tar.gz") as sdist:
                held = sorted(m.name.split("/", 1)[1] for m in sdist if m.isfile() and ".egg-info/" not in m.name)
                self.assertEqual(held, files)


if __name__ == "__main__":
    unittest.main()
