"""Static checks on deploy/aws: nginx exposes two paths only, scripts parse, units keep secrets off the command line."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "aws"
SCRIPTS = sorted(DEPLOY.glob("*.sh"))


def _bash() -> str | None:
    for candidate in (r"C:\Program Files\Git\bin\bash.exe", "/bin/bash", "/usr/bin/bash"):
        if os.path.exists(candidate):
            return candidate
    return shutil.which("bash")


BASH = _bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="bash not available")


def _locations(conf: str) -> dict[str, str]:
    """location header -> body, for the one server block."""
    out = {}
    for m in re.finditer(r"location\s+((?:=\s+)?\S+)\s*\{(.*?)\n    \}", conf, re.S):
        out[" ".join(m.group(1).split())] = m.group(2)
    return out


def test_nginx_allows_only_webhook_and_health():
    conf = (DEPLOY / "nginx-sentinel.conf").read_text(encoding="utf-8")
    locs = _locations(conf)
    assert set(locs) == {"= /api/webhook/github", "= /api/health", "/"}
    assert "return 404" in locs["/"] and "proxy_pass" not in locs["/"]
    for key in ("= /api/webhook/github", "= /api/health"):
        assert "proxy_pass http://127.0.0.1:8000;" in locs[key]
    assert "$request_method != POST" in locs["= /api/webhook/github"]
    assert conf.count("proxy_pass") == 2
    assert re.search(r"listen\s+127\.0\.0\.1:8080\s*;", conf)
    assert re.search(r"client_max_body_size\s+25m\s*;", conf)
    for header, var in (("X-Hub-Signature-256", "$http_x_hub_signature_256"), ("X-GitHub-Event", "$http_x_github_event"), ("X-GitHub-Delivery", "$http_x_github_delivery")):
        assert f"proxy_set_header {header} {var};" in locs["= /api/webhook/github"]
    assert conf.count("server {") == 1


def test_units_keep_secrets_off_the_command_line():
    sentinel = (DEPLOY / "pr-sentinel.service").read_text(encoding="utf-8")
    tunnel = (DEPLOY / "pr-sentinel-tunnel.service").read_text(encoding="utf-8")
    exec_sentinel = re.search(r"^ExecStart=(.*)$", sentinel, re.M).group(1)
    assert "--host 127.0.0.1" in exec_sentinel and "--port 8000" in exec_sentinel and "--workers 1" in exec_sentinel
    assert "Restart=on-failure" in sentinel and "User=pr-sentinel" in sentinel
    assert "ALLOW_INSECURE_DEV" not in sentinel + tunnel
    exec_tunnel = re.search(r"^ExecStart=(.*)$", tunnel, re.M).group(1)
    assert "--url=harpist-parachute-ream.ngrok-free.dev 8080" in exec_tunnel
    assert "authtoken" not in exec_tunnel.lower() and "NGROK_AUTHTOKEN" not in exec_tunnel
    assert "EnvironmentFile=-/etc/pr-sentinel/ngrok.env" in tunnel and "Restart=always" in tunnel


@needs_bash
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_bash_syntax(script):
    r = subprocess.run([BASH, "-n", script.as_posix()], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_shellcheck(script):
    exe = shutil.which("shellcheck")
    if not exe:
        pytest.skip("shellcheck not installed")
    r = subprocess.run([exe, "-S", "warning", script.as_posix()], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_scripts_use_lf_line_endings():
    for path in list(DEPLOY.glob("*.sh")) + list(DEPLOY.glob("*.service")) + [DEPLOY / "nginx-sentinel.conf"]:
        assert b"\r\n" not in path.read_bytes(), path.name


def _fake_aws(tmp_path: Path, missing: tuple[str, ...]) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "aws"
    # $4 is the parameter name in: aws ssm get-parameter --name NAME ...
    script.write_text(
        "#!/usr/bin/env bash\n"
        'name="$4"\n'
        f'for m in {" ".join(missing) or "NONE"}; do [ "$name" = "/treefleet/$m" ] && exit 255; done\n'
        'echo "value-for-${name##*/}"\n',
        encoding="utf-8",
        newline="\n",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bindir


def _render(tmp_path: Path, missing: tuple[str, ...]):
    out = tmp_path / "etc"
    env = {
        **os.environ,
        "PATH": f"{_fake_aws(tmp_path, missing).as_posix()}{os.pathsep}{os.environ['PATH']}",
        "AWS_REGION": "us-east-1",
        "SENTINEL_ENV_DIR": out.as_posix(),
    }
    r = subprocess.run([BASH, (DEPLOY / "render-sentinel-env.sh").as_posix()], capture_output=True, text=True, env=env)
    return r, out


@needs_bash
def test_render_writes_mapped_env_and_pins_autopilot(tmp_path):
    r, out = _render(tmp_path, missing=("DISCORD_GUILD_ID",))  # optional
    assert r.returncode == 0, r.stderr
    main = (out / "env").read_text(encoding="utf-8").splitlines()
    ngrok = (out / "ngrok.env").read_text(encoding="utf-8").splitlines()
    assert "GITHUB_TOKEN=value-for-GH_TOKEN" in main
    assert "CURSOR_API_KEY=value-for-CURSOR_API_KEY" in main
    assert "AUTOPILOT_ANALYZE=true" in main and "AUTOPILOT_APPROVE_FIX=false" in main
    assert "MAX_CONCURRENT_REVIEWS=2" in main
    assert "PR_SENTINEL_BACKEND=cursor" in main  # the fix backend used for the successful Approve Fix on PR #168
    assert "SENTINEL_PUBLIC_URL=https://harpist-parachute-ream.ngrok-free.dev" in main
    assert not any(line.startswith(("ALLOW_INSECURE_DEV", "NGROK_AUTHTOKEN", "DISCORD_GUILD_ID")) for line in main)
    assert ngrok == ["NGROK_AUTHTOKEN=value-for-NGROK_AUTHTOKEN"]
    assert "value-for-" not in r.stdout + r.stderr  # nothing printed
    if os.name != "nt":
        assert stat.S_IMODE((out / "env").stat().st_mode) == 0o600


@needs_bash
def test_render_names_every_missing_parameter_and_writes_nothing(tmp_path):
    r, out = _render(tmp_path, missing=("DISCORD_BOT_TOKEN", "TYPESAFE_API_KEY"))
    assert r.returncode == 1
    assert "/treefleet/DISCORD_BOT_TOKEN" in r.stderr and "/treefleet/TYPESAFE_API_KEY" in r.stderr
    assert "value-for-" not in r.stderr
    assert not (out / "env").exists()


def test_put_secrets_script_never_echoes_values():
    text = (DEPLOY / "put-sentinel-secrets.ps1").read_text(encoding="utf-8")
    assert "-AsSecureString" in text and "--overwrite" not in text and "Overwrite = $true" in text
    assert "--value" not in text  # the value never goes on a command line
    assert not re.search(r"Write-(Host|Output)[^\n]*\$plain", text)


def test_suite_runs_under_this_python():
    assert sys.version_info >= (3, 11)


def test_scripts_are_tracked_executable():
    """A checkout must keep the executable bit: the unit runs render-sentinel-env.sh directly (status=203/EXEC without it)."""
    git = shutil.which("git")
    if not git:
        pytest.skip("git not available")
    r = subprocess.run([git, "ls-files", "-s", "--", "deploy/aws"], cwd=DEPLOY.parents[1], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        pytest.skip("not a git checkout")
    modes = {line.split("\t")[1].rsplit("/", 1)[-1]: line.split()[0] for line in r.stdout.splitlines()}
    scripts = {p.name for p in SCRIPTS}
    assert "update-sentinel.sh" in scripts
    assert {name: modes.get(name) for name in scripts} == {name: "100755" for name in scripts}


def test_update_script_restarts_only_pr_sentinel():
    text = (DEPLOY / "update-sentinel.sh").read_text(encoding="utf-8")
    assert "nginx" not in text.lower() and "treefleet-ui" not in text and "tunnel" not in text.lower()
    commands = [ln.strip() for ln in text.splitlines() if "systemctl" in ln and not ln.lstrip().startswith("#")]
    assert commands, "the update script must restart pr-sentinel"
    for ln in commands:
        assert re.match(r"^(systemctl restart pr-sentinel$|systemctl is-active --quiet pr-sentinel\s*\|\|)", ln), ln
    assert "systemctl restart pr-sentinel" in commands
    assert "set -euo pipefail" in text


def test_update_script_refuses_while_busy_unless_forced():
    text = (DEPLOY / "update-sentinel.sh").read_text(encoding="utf-8")
    assert "'accepted', 'in_progress'" in text  # the task states that block an update
    assert "--force" in text and "exit 4" in text
    assert text.index("busy check") < text.index("git -C \"$APP_DIR\" fetch")  # refused before anything changes
    assert text.index("systemctl restart pr-sentinel") < text.index("verify-sentinel.sh\"")
    assert "previous=$PREV new=$NEW" in text


@needs_bash
def test_update_script_rejects_an_unknown_option():
    r = subprocess.run([BASH, (DEPLOY / "update-sentinel.sh").as_posix(), "--bogus"], capture_output=True, text=True)
    assert r.returncode == 2 and "unknown option" in r.stderr
