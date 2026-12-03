"""The installed epc command (packaging/epicycle_bootstrap.py) and its package.

The fixture kit is a git repository whose bin/epc is a stub printing the kit's lib/release
and its arguments, tagged v0.9.0 and v0.10.0 (as strings, v0.10.0 sorts first), served by a local
bare remote and by file:// archives. The package tests build in a throwaway repository tagged as
a release and install into fresh virtual environments, offline. They run under KIT_PACKAGE_TESTS
(`./check --full` sets it) and need build, setuptools and setuptools-scm in the Python running
them, failing without them; otherwise they skip.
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
STUB = FIXTURES / "bootstrap" / "epc"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
# The kit files the package builds from.
PACKAGE_FILES = ("pyproject.toml", "MANIFEST.in", "packaging", "README.md", "LICENSE")
# Distribution -> the oldest version the build-system tables require; None for any.
BUILD_TOOLS = {"build": None, "setuptools": 77, "setuptools-scm": 8}


# The build output .gitignore ignores, which a local build or editable install leaves behind.
BUILD_OUTPUT = ("__pycache__", "build", "dist", "*.egg-info")


def copy_package_files(root, source):
    """Copies PACKAGE_FILES from root into source, leaving out ignored build output."""
    for name in PACKAGE_FILES:
        if (root / name).is_dir():
            shutil.copytree(root / name, source / name, symlinks=True,
                            ignore=shutil.ignore_patterns(*BUILD_OUTPUT))
        else:
            shutil.copy2(root / name, source / name)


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
    shutil.copy2(STUB, kit / "bin" / "epc")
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
    """A checkout holding a pinned copy whose bin/epc is the stub, its release `pinned`."""
    path = parent / "consumer"
    path.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main", path, cwd=path)
    for directory in ("bin", "lib"):
        (path / ".epicycle" / directory).mkdir(parents=True)
    shutil.copy2(STUB, path / ".epicycle" / "bin" / "epc")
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

    def epc(self, *args, cwd):
        return run(sys.executable, BOOTSTRAP, *args, cwd=cwd, env=self.env).stdout

    def test_the_epc_command_inside_a_consumer_runs_the_pinned_copys_bin_epc_with_its_arguments(self):
        project = consumer(self.dir)
        self.assertEqual(self.epc("doctor", "--from", "a b", cwd=project / "src"), "pinned doctor --from a b\n")

    def test_the_epc_command_outside_a_consumer_runs_the_newest_tags_command_from_a_local_kit_remote(self):
        self.assertEqual(self.epc("install", "1.0.0", cwd=self.outside), "v0.10.0 install 1.0.0\n")
        # The archive is cached: a second run reads the remote's tags alone.
        self.env["EPICYCLE_ARCHIVE"] = f"file://{self.dir}/absent/{{commit}}.tar.gz"
        self.assertEqual(self.epc("doctor", cwd=self.outside), "v0.10.0 doctor\n")

    def test_the_epc_command_caches_a_download_only_once_it_reads_as_the_commits_archive(self):
        newest = COMMITS["v0.10.0"]
        served = self.dir / "served"
        served.mkdir()
        self.env["EPICYCLE_ARCHIVE"] = f"file://{served}/{{commit}}.tar.gz"
        cached = self.dir / "cache" / f"{newest}.tar.gz"
        for name, content in (("a web page", b"<html>portal</html>"),
                              ("another commit's archive", (ARCHIVES / f"{COMMITS['v0.9.0']}.tar.gz").read_bytes())):
            with self.subTest(served=name):
                (served / f"{newest}.tar.gz").write_bytes(content)
                result = run(sys.executable, BOOTSTRAP, "doctor", cwd=self.outside, env=self.env, check=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertRegex(result.stderr, r"^epc: archive (of|for) ")
                self.assertFalse(cached.exists())
        shutil.copy(ARCHIVES / f"{newest}.tar.gz", served)
        self.assertEqual(self.epc("doctor", cwd=self.outside), "v0.10.0 doctor\n")
        self.assertTrue(cached.is_file())

    def test_the_epc_command_downloads_again_over_a_cached_archive_that_fails_to_read(self):
        newest = COMMITS["v0.10.0"]
        cached = self.dir / "cache" / f"{newest}.tar.gz"
        cached.parent.mkdir()
        cached.write_bytes(b"<html>portal</html>")
        self.assertEqual(self.epc("doctor", cwd=self.outside), "v0.10.0 doctor\n")
        self.assertEqual(cached.read_bytes(), (ARCHIVES / f"{newest}.tar.gz").read_bytes())

    def test_the_epc_command_names_a_pinned_copy_it_cannot_run_without_a_traceback(self):
        project = consumer(self.dir)
        (project / ".epicycle" / "bin" / "epc").chmod(0o644)
        result = run(sys.executable, BOOTSTRAP, "doctor", cwd=project, env=self.env, check=False)
        self.assertEqual(result.returncode, 1)
        pinned = project.resolve() / ".epicycle" / "bin" / "epc"
        self.assertEqual(result.stderr, f"epc: cannot run {pinned}: Permission denied\n")

    def test_the_epc_command_with_kit_runs_that_releases_command_inside_a_consumer_too(self):
        project = consumer(self.dir)
        self.assertEqual(self.epc("--kit", "0.9.0", "doctor", cwd=project), "v0.9.0 doctor\n")
        self.assertEqual(self.epc("--kit=v0.10.0", "doctor", cwd=self.outside), "v0.10.0 doctor\n")

    def test_the_epc_command_runs_clone_and_convert_from_the_newest_kit_inside_a_consumer_too(self):
        project = consumer(self.dir)
        self.assertEqual(self.epc("clone", "url", cwd=project), "v0.10.0 clone url\n")
        self.assertEqual(self.epc("convert", cwd=project), "v0.10.0 convert\n")


class PackageSourceTest(unittest.TestCase):
    def test_the_package_tests_build_from_a_source_holding_no_ignored_build_output(self):
        base = Path(tempfile.mkdtemp(dir=TMP))
        root, source = base / "root", base / "source"
        for name in PACKAGE_FILES:
            if (ROOT / name).is_dir():
                (root / name).mkdir(parents=True)
                (root / name / "module.py").write_text("")
            else:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("")
        leftovers = ("packaging/epicycle_bootstrap.egg-info/PKG-INFO", "packaging/__pycache__/module.pyc",
                     "packaging/build/lib/module.py", "packaging/dist/package.whl")
        for leftover in leftovers:
            (root / leftover).parent.mkdir(parents=True, exist_ok=True)
            (root / leftover).write_text("")
        source.mkdir()
        copy_package_files(root, source)
        copied = sorted(str(p.relative_to(source)) for p in source.rglob("*") if p.is_file())
        self.assertEqual(copied, sorted([*(n for n in PACKAGE_FILES if not (ROOT / n).is_dir()),
                                         *(f"{n}/module.py" for n in PACKAGE_FILES if (ROOT / n).is_dir())]))


@unittest.skipUnless(os.environ.get("KIT_PACKAGE_TESTS"), "./check --full runs the package tests")
class PackageTest(unittest.TestCase):
    """The package built once, as the release workflow builds it, from a throwaway repository
    tagged VERSION."""

    VERSION = "1.2.3"

    @classmethod
    def setUpClass(cls):
        missing = missing_build_tools()
        if missing:
            raise AssertionError("the package tests build with python -m build --no-isolation, which needs "
                                 f"the build tools in this Python ({sys.executable}): {', '.join(missing)}; "
                                 "set up a build venv as DEVELOPMENT.md (Tests) says")
        cls.dir = Path(tempfile.mkdtemp(dir=TMP))
        cls.tag = f"v{cls.VERSION}"
        cls.source = cls.dir / "source"
        run("git", "init", "-q", "-b", "main", cls.source, cwd=cls.dir)
        copy_package_files(ROOT, cls.source)
        git("add", "-A", cwd=cls.source)
        git("commit", "-qm", "feat: package", cwd=cls.source)
        git("tag", "-a", cls.tag, "-m", f"Release {cls.tag}", cwd=cls.source)
        workflow = WORKFLOW.read_text()
        cls.trigger = re.search(r"tags:\s*\n\s*- \"([^\"]+)\"", workflow).group(1)
        cls.builds = re.findall(r"- run: python -m build(.*)", workflow)
        for arguments in cls.builds:
            run(sys.executable, "-m", "build", *arguments.split(), cwd=cls.source)
        cls.dists = cls.source / "dist"
        cls.venvs = 0

    def venv(self, *requirements):
        """A fresh virtual environment with requirements installed from the built package alone."""
        type(self).venvs += 1
        path = self.dir / f"venv-{self.venvs}"
        run(sys.executable, "-m", "venv", path, cwd=self.dir)
        run(path / "bin" / "python", "-m", "pip", "install", "-q", "--disable-pip-version-check",
            "--no-index", "--find-links", self.dists, *requirements, cwd=self.dir)
        return path

    def installed(self, venv, name):
        return run(venv / "bin" / "python", "-c", f"import importlib.metadata as m; print(m.version({name!r}))",
                   cwd=self.dir).stdout.strip()

    def test_the_package_builds_with_python_m_build_and_installs_into_a_fresh_virtual_environment(self):
        venv = self.venv("epicycle")
        self.assertEqual(self.installed(venv, "epicycle"), self.VERSION)
        project = consumer(self.dir / "package")
        result = run(venv / "bin" / "epc", "doctor", cwd=project, env=ENV)
        self.assertEqual(result.stdout, "pinned doctor\n")

    def test_the_package_installs_epc_and_no_epicycle_command(self):
        venv = self.venv("epicycle")
        self.assertFalse((venv / "bin" / "epicycle").exists())
        env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(REMOTE),
                   EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz")
        outside = self.dir / "epc-outside"
        outside.mkdir()
        project = consumer(self.dir / "epc")
        for cwd, expected in ((project, "pinned doctor -v\n"), (outside, "v0.10.0 doctor -v\n")):
            with self.subTest(cwd=cwd.name):
                self.assertEqual(run(venv / "bin" / "epc", "doctor", "-v", cwd=cwd, env=env).stdout, expected)

    def test_the_package_builds_at_the_version_of_the_tag_the_release_workflow_runs_for(self):
        self.assertTrue(re.fullmatch(self.trigger.replace(".", r"\."), self.tag), self.trigger)
        self.assertEqual(len(self.builds), 1, self.builds)
        built = sorted(p.name for p in self.dists.iterdir())
        self.assertEqual(built, [f"epicycle-{self.VERSION}-py3-none-any.whl", f"epicycle-{self.VERSION}.tar.gz"])

    def test_the_release_workflow_publishes_the_build_from_the_pypi_environment_alone(self):
        workflow = WORKFLOW.read_text()
        self.assertEqual(re.findall(r"environment: (\S+)", workflow), ["pypi"])
        self.assertEqual(len(re.findall(r"uses: pypa/gh-action-pypi-publish@", workflow)), 1)
        self.assertEqual(re.findall(r"--outdir (\S+)", workflow), ["dist"])
        self.assertNotIn("packages-dir", workflow)  # the publish action's default, dist/

    def test_the_sdist_holds_the_package_files_alone(self):
        with tarfile.open(self.dists / f"epicycle-{self.VERSION}.tar.gz") as sdist:
            held = sorted(m.name.split("/", 1)[1] for m in sdist if m.isfile() and ".egg-info/" not in m.name)
        self.assertEqual(held, ["LICENSE", "PKG-INFO", "README.md", "packaging/epicycle_bootstrap.py",
                                "pyproject.toml", "setup.cfg"])


if __name__ == "__main__":
    unittest.main()
