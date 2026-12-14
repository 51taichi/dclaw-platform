from __future__ import annotations

import os
from pathlib import Path
import subprocess


SCRIPT = Path(__file__).parents[3] / "deploy/parallel/switch-alibaba-site.sh"
SITE = """server {
    location ^~ /dclaw-bot/ {
        proxy_pass http://127.0.0.1:18089/;
    }
    location / {
        proxy_pass http://127.0.0.1:18088;
        proxy_set_header Host $host;
    }
}
"""


def run_switch(tmp_path: Path, mode: str, *, fail_validation: bool = False, staged: bool = False):
    site = tmp_path / "dclaw"
    if not site.exists():
        site.write_text(SITE)
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir(exist_ok=True)
    for name, source in {
        "id": "#!/bin/sh\necho 0\n",
        "flock": "#!/bin/sh\nexit 0\n",
        "docker": (
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  *QWENPAW_PUBLIC_BASE_URL*) if [ "$STAGED" = 1 ]; then '
            'echo http://127.0.0.1:19088; else echo https://dclaw.deepmega.cn; fi ;;\n'
            '  *QWENPAW_ENABLED_CHANNELS*) if [ "$STAGED" = 1 ]; then echo console; fi ;;\n'
            "esac\n"
        ),
        "curl": (
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  *api/health/ready*) echo \'{"status":"degraded",'
            '"knowledge_worker_ready":true,"local_gateways_expected":1,'
            '"local_gateways_ready":0,"agents_expected":36,"agents_ready":36,'
            '"plugins_expected":2,"plugins_ready":2,"control_commands_failed":0,'
            '"startup_hooks_failed":0}\' ;;\n'
            "esac\nexit 0\n"
        ),
        "nginx": (
            "#!/bin/sh\n"
            'if [ "$1" = "-t" ] && [ -f "$NGINX_FAIL_ONCE" ]; then\n'
            '  rm "$NGINX_FAIL_ONCE"\n  exit 1\nfi\nexit 0\n'
        ),
    }.items():
        executable = mock_bin / name
        executable.write_text(source)
        executable.chmod(0o755)
    fail_once = tmp_path / "fail-once"
    if fail_validation:
        fail_once.touch()
    env = os.environ | {
        "PATH": f"{mock_bin}:{os.environ['PATH']}",
        "DCLAW_SITE_CONFIG": str(site),
        "DCLAW_SWITCH_BACKUP_DIR": str(tmp_path / "backups"),
        "DCLAW_SWITCH_LOCK": str(tmp_path / "switch.lock"),
        "NGINX_FAIL_ONCE": str(fail_once),
        "STAGED": "1" if staged else "0",
    }
    result = subprocess.run(["bash", str(SCRIPT), mode], env=env, capture_output=True, text=True)
    return result, site


def test_switch_only_changes_main_site_and_can_return_to_old(tmp_path):
    status, site = run_switch(tmp_path, "status")
    assert status.returncode == 0
    assert "active=old" in status.stdout

    switched, _ = run_switch(tmp_path, "new")
    assert switched.returncode == 0, switched.stderr
    assert "proxy_pass http://127.0.0.1:19088;" in site.read_text()
    assert "proxy_pass http://127.0.0.1:18089/;" in site.read_text()

    restored, _ = run_switch(tmp_path, "old")
    assert restored.returncode == 0, restored.stderr
    assert site.read_text() == SITE
    assert len(list((tmp_path / "backups").iterdir())) == 2


def test_failed_nginx_validation_restores_old_site(tmp_path):
    failed, site = run_switch(tmp_path, "new", fail_validation=True)
    assert failed.returncode != 0
    assert site.read_text() == SITE


def test_staged_console_only_stack_cannot_receive_formal_traffic(tmp_path):
    refused, site = run_switch(tmp_path, "new", staged=True)
    assert refused.returncode != 0
    assert site.read_text() == SITE
    assert not (tmp_path / "backups").exists()
