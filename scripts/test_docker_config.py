#!/usr/bin/env python3
"""Tests for the private Docker config of actions/setup-toolchain (ALL-1569).

IsolationStepTest runs the step's bash the way the runner does, with a stub
`docker`. ParallelJobsTest runs two jobs at the same time against a real Docker
daemon and shows that they break each other without the step and not with it.
It starts containers, so it runs only with CICD_DOCKER_TESTS=1 (self-test.yml).

Run from the repo root: python3 -m unittest discover -s scripts
Needs PyYAML; skipped without it.
"""
import base64
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
STEP_NAME = "Use a Docker config of this job only"
BASH = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
OWN_ENV = ("DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY",
           "DOCKER_CERT_PATH", "BUILDX_CONFIG", "BUILDX_BUILDER")


def load(path):
    with open(os.path.join(ROOT, path)) as fh:
        return yaml.safe_load(fh)


class Job:
    """One runner job: own RUNNER_TEMP and GITHUB_ENV, shared HOME."""

    def __init__(self, base, name, home, **env):
        self.name = name
        self.temp = os.path.join(base, name)
        os.makedirs(self.temp)
        self.github_env = os.path.join(base, name + ".env")
        open(self.github_env, "w").close()
        self.env = {k: v for k, v in os.environ.items() if k not in OWN_ENV}
        self.env.update(HOME=home, RUNNER_TEMP=self.temp, GITHUB_ENV=self.github_env, **env)

    def isolate(self):
        step = load("actions/setup-toolchain/action.yml")["runs"]["steps"][0]
        res = subprocess.run(BASH + [step["run"]], env=self.env, capture_output=True, text=True)
        exported = {}
        with open(self.github_env) as fh:
            for line in fh:
                key, _, value = line.rstrip("\n").partition("=")
                exported[key] = value
        self.env.update(exported)  # the runner gives these to every later step
        return res, exported

    def start(self, *cmd, **kw):
        return subprocess.Popen(cmd, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, **kw)

    def run(self, *cmd, stdin=None, check=True):
        res = subprocess.run(cmd, env=self.env, input=stdin, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, timeout=120)
        if check and res.returncode != 0:
            raise AssertionError(f"job {self.name}: {' '.join(cmd)}\n{res.stdout}")
        return res


@unittest.skipIf(yaml is None, "PyYAML not installed")
class IsolationStepTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.home = os.path.join(self.dir, "home")
        self.shared = os.path.join(self.home, ".docker")
        os.makedirs(self.shared)
        bindir = os.path.join(self.dir, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "docker"), "w") as fh:
            fh.write('#!/bin/bash\n[ "$*" = "context show" ] && echo "${STUB_CONTEXT:-default}"\n')
        os.chmod(os.path.join(bindir, "docker"), 0o755)
        self.path = bindir + ":" + os.environ["PATH"]

    def job(self, name="a", **env):
        return Job(self.dir, name, self.home, PATH=self.path, **env)

    def isolate(self, job):
        res, exported = job.isolate()
        self.assertEqual(res.returncode, 0, res.stderr)
        return exported

    def test_parallel_jobs_get_different_private_dirs(self):
        a, b = self.job("a"), self.job("b")
        conf_a, conf_b = self.isolate(a)["DOCKER_CONFIG"], self.isolate(b)["DOCKER_CONFIG"]
        self.assertNotEqual(conf_a, conf_b)
        for job, conf in ((a, conf_a), (b, conf_b)):
            self.assertTrue(conf.startswith(job.temp + "/"))
            self.assertEqual(stat.S_IMODE(os.stat(conf).st_mode), 0o700)
            self.assertEqual(os.listdir(conf), [])

    def test_credentials_are_not_copied(self):
        with open(os.path.join(self.shared, "config.json"), "w") as fh:
            fh.write('{"auths":{"ghcr.io":{"auth":"c3R1Yg=="}}}')
        conf = self.isolate(self.job())["DOCKER_CONFIG"]
        self.assertFalse(os.path.exists(os.path.join(conf, "config.json")))

    def test_shared_docker_config_env_is_replaced(self):
        exported = self.isolate(self.job(DOCKER_CONFIG=self.shared))
        self.assertNotEqual(exported["DOCKER_CONFIG"], self.shared)

    def test_second_call_keeps_the_config(self):
        job = self.job()
        first = dict(self.isolate(job))
        self.assertEqual(self.isolate(job), first)
        self.assertEqual(len(os.listdir(job.temp)), 1)

    def test_user_plugins_stay_available(self):
        plugins = os.path.join(self.shared, "cli-plugins")
        os.makedirs(plugins)
        for name, mode in (("docker-buildx", 0o755), ("docker-compose", 0o755), ("docker-noexec", 0o644)):
            with open(os.path.join(plugins, name), "w") as fh:
                fh.write("#!/bin/sh\n")
            os.chmod(os.path.join(plugins, name), mode)
        os.symlink("/nonexistent", os.path.join(plugins, "docker-dangling"))
        os.makedirs(os.path.join(plugins, "docker-directory"))
        with open(os.path.join(plugins, "docker-unreadable"), "w") as fh:
            fh.write("x")
        os.chmod(os.path.join(plugins, "docker-unreadable"), 0o111)
        linked = os.path.join(self.isolate(self.job())["DOCKER_CONFIG"], "cli-plugins")
        self.assertEqual(sorted(os.listdir(linked)), ["docker-buildx", "docker-compose"])
        self.assertTrue(os.access(os.path.join(linked, "docker-buildx"), os.X_OK))
        self.assertFalse(os.path.islink(os.path.join(linked, "docker-buildx")))

    def test_selected_context_is_kept(self):
        os.makedirs(os.path.join(self.shared, "contexts", "meta", "x"))
        exported = self.isolate(self.job(STUB_CONTEXT="rootless"))
        self.assertEqual(exported["DOCKER_CONTEXT"], "rootless")
        self.assertTrue(os.path.isdir(os.path.join(exported["DOCKER_CONFIG"], "contexts", "meta", "x")))

    def test_docker_host_wins_over_context(self):
        os.makedirs(os.path.join(self.shared, "contexts"))
        exported = self.isolate(self.job(STUB_CONTEXT="rootless", DOCKER_HOST="unix:///x.sock"))
        self.assertEqual(list(exported), ["DOCKER_CONFIG"])

    def test_buildx_config_override_is_moved(self):
        exported = self.isolate(self.job(BUILDX_CONFIG="/shared/buildx"))
        self.assertEqual(exported["BUILDX_CONFIG"], exported["DOCKER_CONFIG"] + "/buildx")

    def test_buildx_config_override_is_moved_when_config_is_already_private(self):
        private = os.path.join(self.dir, "a", "own")
        job = self.job(DOCKER_CONFIG=private, BUILDX_CONFIG="/shared/buildx")
        os.makedirs(private)
        self.assertEqual(self.isolate(job), {"BUILDX_CONFIG": private + "/buildx"})

    def buildx_dir(self, path):
        """A used buildx directory: machine defaults and the shared state."""
        os.makedirs(os.path.join(path, "instances"))
        for name in ("buildkitd.default.toml", "current", "instances/other"):
            with open(os.path.join(path, name), "w") as fh:
                fh.write("# " + path)

    def assertOnlyDefaults(self, config, source):
        self.assertEqual(os.listdir(os.path.join(config, "buildx")), ["buildkitd.default.toml"])
        with open(os.path.join(config, "buildx", "buildkitd.default.toml")) as fh:
            self.assertEqual(fh.read(), "# " + source)

    def test_only_buildkit_defaults_are_copied_from_buildx(self):
        source = os.path.join(self.shared, "buildx")
        self.buildx_dir(source)
        self.assertOnlyDefaults(self.isolate(self.job())["DOCKER_CONFIG"], source)

    def test_buildkit_defaults_come_from_buildx_config_when_set(self):
        self.buildx_dir(os.path.join(self.shared, "buildx"))
        source = os.path.join(self.dir, "machine-buildx")
        self.buildx_dir(source)
        self.assertOnlyDefaults(self.isolate(self.job(BUILDX_CONFIG=source))["DOCKER_CONFIG"], source)

    def test_tls_client_certificates_stay_available(self):
        exported = self.isolate(self.job(DOCKER_HOST="tcp://x:2376", DOCKER_TLS_VERIFY="1"))
        self.assertEqual(exported["DOCKER_CERT_PATH"], self.shared)

    def test_works_without_home(self):
        job = self.job()
        del job.env["HOME"]
        self.assertIn("DOCKER_CONFIG", self.isolate(job))


@unittest.skipIf(yaml is None, "PyYAML not installed")
class StepOrderTest(unittest.TestCase):
    DOCKER = re.compile(r"^docker/|/actions/docker-build-push@|\bdocker (login|build|buildx|run|pull|push|compose)\b")

    def test_isolation_is_the_first_step_of_setup_toolchain(self):
        steps = load("actions/setup-toolchain/action.yml")["runs"]["steps"]
        self.assertEqual(steps[0].get("name"), STEP_NAME)
        self.assertNotIn("if", steps[0])

    def test_workflow_jobs_run_setup_toolchain_before_docker(self):
        checked = 0
        folder = os.path.join(ROOT, ".github", "workflows")
        for name in sorted(os.listdir(folder)):
            for job_id, job in load(os.path.join(".github", "workflows", name))["jobs"].items():
                ready = False
                for step in job.get("steps", []):
                    if "/actions/setup-toolchain" in step.get("uses", ""):
                        ready = True
                    elif self.DOCKER.search(step.get("uses", "") or step.get("run", "")):
                        checked += 1
                        self.assertTrue(ready, f"{name}: job {job_id} uses docker before setup-toolchain")
        self.assertGreaterEqual(checked, 3)  # build-and-deploy build, pr-checks build + run


REGISTRY = "127.0.0.1:5015"
PASSWORD = "local-test-only"


@unittest.skipIf(yaml is None, "PyYAML not installed")
@unittest.skipUnless(os.environ.get("CICD_DOCKER_TESTS") == "1", "CICD_DOCKER_TESTS=1 not set")
class ParallelJobsTest(unittest.TestCase):
    """Two jobs, one user, one daemon. Same docker calls as the v5 build job:
    `buildx create --use`, `docker login`, `buildx build --push`, then the post
    steps `docker logout` and `buildx rm`."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.dir, ignore_errors=True)
        users = "".join(
            subprocess.run(["docker", "run", "--rm", "--entrypoint", "htpasswd", "httpd:2-alpine", "-Bbn", user, PASSWORD],
                           check=True, stdout=subprocess.PIPE, text=True).stdout.strip() + "\n"
            for user in ("a", "b"))
        with open(os.path.join(cls.dir, "htpasswd"), "w") as fh:
            fh.write(users)
        cid = subprocess.run(
            ["docker", "run", "-d", "--rm", "-p", REGISTRY + ":5000", "-v", cls.dir + "/htpasswd:/htpasswd:ro",
             "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=test",
             "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/htpasswd", "registry:2"],
            check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
        cls.addClassCleanup(subprocess.run, ["docker", "rm", "-f", cid], stdout=subprocess.DEVNULL)

    def jobs(self, case, isolated):
        base = os.path.join(self.dir, case)
        home = os.path.join(base, "home")
        os.makedirs(os.path.join(home, ".docker"))
        plugins = os.path.expanduser("~/.docker/cli-plugins")
        if os.path.isdir(plugins):
            os.symlink(plugins, os.path.join(home, ".docker", "cli-plugins"))
        pair = [Job(base, name, home) for name in ("a", "b")]
        for job in pair:
            if isolated:
                res, _ = job.isolate()
                self.assertEqual(res.returncode, 0, res.stderr)
            job.builder = f"cicd-test-{case}-{job.name}"
            self.addCleanup(subprocess.run, ["docker", "rm", "-fv", f"buildx_buildkit_{job.builder}0"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for job in pair:  # both are set up before either builds
            job.run("docker", "buildx", "create", "--name", job.builder, "--driver", "docker-container",
                    "--driver-opt", "network=host", "--bootstrap", "--use")
            for attempt in range(10):  # the registry may still be starting
                res = job.run("docker", "login", REGISTRY, "-u", job.name, "--password-stdin",
                              stdin=PASSWORD, check=attempt == 9)
                if res.returncode == 0:
                    break
                time.sleep(1)
        return pair

    def build_args(self, job, seconds):
        context = os.path.join(job.temp, "context")
        os.makedirs(context)
        with open(os.path.join(context, "Dockerfile"), "w") as fh:
            fh.write(f"FROM busybox\nRUN echo started-$((40+2)) && sleep {seconds}\n")
        return ["docker", "buildx", "build", "--progress=plain", "--push",
                "-t", f"{REGISTRY}/{job.name}:test", context]

    def run_pair(self, a, b):
        """Job b builds and finishes while the build of job a is running."""
        build_a = a.start(*self.build_args(a, 15))
        watchdog = threading.Timer(180, build_a.kill)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        log = []
        for line in build_a.stdout:
            log.append(line)
            if "started-42" in line:
                break
        res_b = b.run(*self.build_args(b, 1), check=False)
        self.finish(b)
        rest, _ = build_a.communicate(timeout=120)
        return build_a.returncode, "".join(log) + rest, res_b

    def finish(self, job):
        job.run("docker", "logout", REGISTRY)
        job.run("docker", "buildx", "rm", job.builder, check=False)

    def login_user(self, job):
        path = os.path.join(job.env.get("DOCKER_CONFIG", job.env["HOME"] + "/.docker"), "config.json")
        with open(path) as fh:
            auth = json.load(fh).get("auths", {}).get(REGISTRY, {}).get("auth")
        return base64.b64decode(auth).decode().split(":")[0] if auth else None

    def current_builder(self, job):
        return re.search(r"^Name:\s+(\S+)", job.run("docker", "buildx", "inspect").stdout, re.M).group(1)

    def test_shared_config_breaks_the_other_job(self):
        a, b = self.jobs("shared", isolated=False)
        self.assertEqual(self.current_builder(a), b.builder)
        self.assertEqual(self.login_user(a), "b")
        code_a, log_a, _ = self.run_pair(a, b)
        self.assertNotEqual(code_a, 0, log_a)

    def test_private_config_keeps_the_jobs_apart(self):
        a, b = self.jobs("private", isolated=True)
        for job in (a, b):
            self.assertEqual(self.current_builder(job), job.builder)
            self.assertEqual(self.login_user(job), job.name)
        code_a, log_a, res_b = self.run_pair(a, b)
        self.assertEqual(res_b.returncode, 0, res_b.stdout)
        self.assertEqual(code_a, 0, log_a)
        self.assertEqual(self.login_user(a), "a")
        self.finish(a)
        for job in (a, b):
            self.assertIsNone(self.login_user(job))
        self.assertEqual([n for n in os.listdir(a.env["HOME"] + "/.docker") if n != "cli-plugins"], [])


if __name__ == "__main__":
    unittest.main()
