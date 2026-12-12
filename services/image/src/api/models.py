from __future__ import annotations

from fastapi import APIRouter, Request

from src.models.response import ModelInfoResponse, ModelsListResponse, RoutingSnapshotResponse
from src.services.routing import current_policy

router = APIRouter()


@router.get("/models", response_model=ModelsListResponse)
async def list_models(request: Request) -> ModelsListResponse:
    policy = current_policy(request.app.state.settings)
    models = [
        ModelInfoResponse(
            id=m.id,
            name=m.name,
            provider=m.provider,
            aspect_ratios=list(m.aspect_ratios) if m.aspect_ratios is not None else None,
            grounding=m.grounding,
            search_types=list(m.search_types),
        )
        for m in policy.models.values()
    ]
    return ModelsListResponse(models=models, routing=RoutingSnapshotResponse(**policy.snapshot()))
