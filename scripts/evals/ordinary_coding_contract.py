"""Provider-free ordinary-coding evaluation source treatment.

Source evidence is an experimental input, not a registered mutation inventory.
Queue these Tasks through queue_task_for_session without planner_contract and
keep their normal plan_position/profile/stage. Never discard a supplied contract.
The treatment must be predeclared independently of generated proposals.
"""

from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)


def materialize_ordinary_coding_sources(ctx, *, expected_paths, supporting_paths):
    if ctx.planner_contract is not None:
        raise ValueError("ordinary coding treatment cannot replace a supplied contract")
    materialization = materialize_planner_source_context(
        ctx.orchestration_state.project_dir,
        task_description=ctx.prompt,
        expected_paths=expected_paths,
        supporting_paths=supporting_paths,
    )
    ctx.planner_source_materialization = materialization
    return materialization
