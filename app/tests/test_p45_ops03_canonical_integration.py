"""P45-OPS-03 canonical provider-free stored-plan admission contracts."""

import json

import pytest


SAFE_STEPS = [
    {
        "step_number": 1,
        "description": "Write the isolated lifecycle marker",
        "commands": [],
        "verification": None,
        "rollback": None,
        "expected_files": ["ops03-marker.txt"],
        "ops": [
            {
                "op": "write_file",
                "path": "ops03-marker.txt",
                "content": "P45-OPS-03\n",
            }
        ],
    }
]


def test_provider_free_stored_plan_marker_admits_only_structured_ops():
    from app.services.orchestration.worker_boundary import (
        provider_free_stored_plan_admission,
    )

    steps = json.dumps(SAFE_STEPS, separators=(",", ":"))
    marker = provider_free_stored_plan_admission(steps)

    assert marker is not None
    assert marker["version"] == 1
    assert marker["mode"] == "ops_only"
    assert (
        provider_free_stored_plan_admission(
            json.dumps(
                [
                    {
                        **SAFE_STEPS[0],
                        "commands": ["python3 -c 'print(\"unsafe\")'"],
                    }
                ]
            )
        )
        is None
    )
    verified_steps = json.dumps(
        [
            {
                **SAFE_STEPS[0],
                "verification": (
                    'python3 -c "import pathlib; '
                    "print(pathlib.Path('ops03-marker.txt').exists())"
                    '"'
                ),
            }
        ]
    )
    assert provider_free_stored_plan_admission(verified_steps) is not None
    assert (
        provider_free_stored_plan_admission(
            json.dumps([{**SAFE_STEPS[0], "verification": "test -f ops03-marker.txt"}])
        )
        is None
    )
    read_only_steps = json.dumps(
        [
            {
                "step_number": 1,
                "description": "Inspect the isolated task workspace",
                "commands": ["pwd"],
                "verification": None,
                "rollback": None,
                "expected_files": [],
                "ops": [],
            }
        ]
    )
    read_only_marker = provider_free_stored_plan_admission(read_only_steps)
    assert read_only_marker is not None
    assert read_only_marker["mode"] == "read_only"


def test_provider_free_canonical_celery_admission_requires_server_marker(monkeypatch):
    import app.celery_app as celery_module
    from app.services.orchestration.worker_boundary import (
        PROVIDER_FREE_STORED_PLAN_CONTEXT_KEY,
        provider_free_stored_plan_admission,
    )

    monkeypatch.setenv("ORCHESTRATOR_PROVIDER_FREE_MODE", "1")
    monkeypatch.setattr(celery_module.settings, "ENABLE_TEST_RUNTIME_BACKENDS", True)
    for name in (
        "AGENT_BACKEND",
        "PLANNING_BACKEND",
        "EXECUTION_BACKEND",
        "DEBUG_REPAIR_BACKEND",
        "REPAIR_BACKEND",
        "COMPLETION_REPAIR_BACKEND",
    ):
        monkeypatch.setattr(celery_module.settings, name, "stub_success")
    monkeypatch.setattr(celery_module.settings, "RUNTIME_WORKSPACE_ENABLED", False)

    with pytest.raises(celery_module.WorkerBoundaryViolation):
        celery_module._validate_provider_free_task(
            "app.tasks.worker.execute_orchestration_task",
            task_kwargs={"context": {}},
        )

    marker = provider_free_stored_plan_admission(
        json.dumps(SAFE_STEPS, separators=(",", ":"))
    )
    celery_module._validate_provider_free_task(
        "app.tasks.worker.execute_orchestration_task",
        task_kwargs={"context": {PROVIDER_FREE_STORED_PLAN_CONTEXT_KEY: marker}},
    )


def test_provider_free_canonical_celery_send_task_reads_positional_task_kwargs(
    monkeypatch,
):
    import app.celery_app as celery_module
    from app.services.orchestration.worker_boundary import (
        PROVIDER_FREE_STORED_PLAN_CONTEXT_KEY,
        provider_free_stored_plan_admission,
    )

    monkeypatch.setenv("ORCHESTRATOR_PROVIDER_FREE_MODE", "1")
    monkeypatch.setattr(celery_module.settings, "ENABLE_TEST_RUNTIME_BACKENDS", True)
    for name in (
        "AGENT_BACKEND",
        "PLANNING_BACKEND",
        "EXECUTION_BACKEND",
        "DEBUG_REPAIR_BACKEND",
        "REPAIR_BACKEND",
        "COMPLETION_REPAIR_BACKEND",
    ):
        monkeypatch.setattr(celery_module.settings, name, "stub_success")
    monkeypatch.setattr(celery_module.settings, "RUNTIME_WORKSPACE_ENABLED", False)

    marker = provider_free_stored_plan_admission(
        json.dumps(SAFE_STEPS, separators=(",", ":"))
    )
    task_kwargs = {"context": {PROVIDER_FREE_STORED_PLAN_CONTEXT_KEY: marker}}
    extracted = celery_module._task_kwargs_from_send_task_call(
        ("app.tasks.worker.execute_orchestration_task", (), task_kwargs),
        {},
    )
    assert extracted == task_kwargs
