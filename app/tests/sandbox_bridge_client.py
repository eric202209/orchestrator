"""A Launcher client that binds plain test requests the way the Gateway does."""

from __future__ import annotations

from dataclasses import replace

from app.services.sandbox_bridge.authorization import input_sha256, operation_sha256
from app.services.sandbox_bridge.contract import (
    MAX_REQUEST_AGE_SECONDS,
    ExecutionRequest,
)
from app.services.sandbox_bridge.host_service import probe_request
from app.services.sandbox_bridge.transport import SandboxClient


def bind(request: ExecutionRequest, launcher_epoch: int) -> ExecutionRequest:
    probe = probe_request(launcher_epoch)
    return replace(
        request,
        task_id=probe.task_id,
        execution_id=probe.execution_id,
        version=2,
        authorization={
            **probe.authorization,
            "operation_sha256": operation_sha256(
                execution_profile=request.execution_profile,
                code=request.code,
                timeout_seconds=request.timeout_seconds,
            ),
            "input_sha256": input_sha256(request.code),
            "nonce": request.request_id,
            "issued_at": request.issued_at,
            "expires_at": request.issued_at + MAX_REQUEST_AGE_SECONDS,
        },
    )


class BindingClient(SandboxClient):
    def execute(self, request):
        return super().execute(bind(request, self.launcher_epoch()))
