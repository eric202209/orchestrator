"""The supported startup contract accepts a healthy configured broker."""

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest
import redis


START = Path(__file__).resolve().parents[2] / "start.sh"


def test_start_redis_reuses_configured_isolated_broker(tmp_path):
    if not shutil.which("redis-server"):
        pytest.skip("redis-server unavailable")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    broker_url = f"redis://127.0.0.1:{port}/0"
    server = subprocess.Popen(
        [
            "redis-server",
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        client = redis.Redis.from_url(broker_url)
        for _ in range(50):
            try:
                if client.ping():
                    break
            except redis.RedisError:
                time.sleep(0.05)
        else:
            pytest.fail("isolated Redis did not start")

        env = {**os.environ, "CELERY_BROKER_URL": broker_url}
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; require_port_available() { return 91; }; start_redis',
                "_",
                str(START),
            ],
            env=env,
            text=True,
            capture_output=True,
            timeout=8,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Configured Redis broker is responding" in result.stdout
        assert client.ping()
    finally:
        server.terminate()
        server.wait(timeout=5)


def test_configured_redis_ping_uses_separate_password(tmp_path):
    if not shutil.which("redis-server"):
        pytest.skip("redis-server unavailable")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    password = "startup-contract-password"
    broker_url = f"redis://127.0.0.1:{port}/0"
    server = subprocess.Popen(
        [
            "redis-server",
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--requirepass",
            password,
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        client = redis.Redis.from_url(broker_url, password=password)
        for _ in range(50):
            try:
                if client.ping():
                    break
            except redis.RedisError:
                time.sleep(0.05)
        else:
            pytest.fail("authenticated Redis did not start")

        env = {
            **os.environ,
            "CELERY_BROKER_URL": broker_url,
            "CELERY_BROKER_PASSWORD": password,
        }
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; configured_redis_ping',
                "_",
                str(START),
            ],
            env=env,
            text=True,
            capture_output=True,
            timeout=8,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.terminate()
        server.wait(timeout=5)


def test_private_shared_redis_startup_requires_bind_and_authentication(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "EXECUTION_ENABLED": "true",
        "CELERY_BROKER_URL": "redis://172.31.255.2:6379/0",
        "CELERY_RESULT_BACKEND": "redis://172.31.255.2:6379/1",
        "ORCHESTRATOR_REDIS_BIND_ADDRESS": "172.31.255.2",
        "CELERY_BROKER_PASSWORD": "startup-contract-password",
    }
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; validate_canonical_redis_config',
            "_",
            str(START),
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=8,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    missing_password = dict(env)
    missing_password.pop("CELERY_BROKER_PASSWORD")
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; validate_canonical_redis_config',
            "_",
            str(START),
        ],
        env=missing_password,
        text=True,
        capture_output=True,
        timeout=8,
        check=False,
    )
    assert result.returncode != 0
    assert "CELERY_BROKER_PASSWORD" in result.stderr
