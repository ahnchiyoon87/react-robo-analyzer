"""파이프라인 제어 API 라우터

분석 파이프라인 상태 조회 및 제어 관련 API 엔드포인트.
"""

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from analyzer.pipeline_control import pipeline_controller
from config.settings import settings


router = APIRouter(prefix=settings.api_prefix, tags=["pipeline"])
logger = logging.getLogger(__name__)


# =============================================================================
# 요청/응답 모델
# =============================================================================

class PipelineControlRequest(BaseModel):
    """파이프라인 제어 요청"""
    action: str  # "pause" | "resume" | "stop"


# =============================================================================
# 파이프라인 제어 API
# =============================================================================

@router.get("/pipeline/status")
async def get_pipeline_status():
    """파이프라인 상태 조회
    
    Response: JSON
        { currentPhase, phaseName, isPaused, isStopped, phaseProgress, phases: [...] }
    """
    return pipeline_controller.get_status()


@router.get("/pipeline/phases")
async def get_pipeline_phases():
    """파이프라인 단계 정보 조회
    
    Response: JSON
        [{ phase, name, description, order, canPause }, ...]
    """
    return pipeline_controller.get_phases_info()


@router.post("/pipeline/control")
async def control_pipeline(body: PipelineControlRequest):
    """파이프라인 제어 (일시정지/재개/중단)
    
    Request Body:
        action: "pause" | "resume" | "stop"
    
    Response: JSON
        { success, action, status: { ... } }
    """
    action = body.action.lower()
    
    logger.info("[API] 파이프라인 제어 | action=%s", action)
    
    success = False
    if action == "pause":
        success = pipeline_controller.pause()
    elif action == "resume":
        success = pipeline_controller.resume()
    elif action == "stop":
        success = pipeline_controller.stop()
    else:
        raise HTTPException(400, f"알 수 없는 액션: {action}")
    
    return {
        "success": success,
        "action": action,
        "status": pipeline_controller.get_status()
    }
