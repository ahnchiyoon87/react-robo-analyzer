"""파이프라인 서비스

분석 파이프라인 제어 관련 비즈니스 로직.
"""

import logging
from typing import Dict, Any

from analyzer.pipeline_control import pipeline_controller, PipelinePhase
from util.utility_tool import log_process


logger = logging.getLogger(__name__)


class PipelineService:
    """파이프라인 서비스
    
    분석 파이프라인 제어 관련 비즈니스 로직을 담당합니다.
    """
    
    def get_status(self) -> Dict[str, Any]:
        """파이프라인 상태 조회
        
        Returns:
            파이프라인 상태 정보
        """
        state = pipeline_controller.get_state()
        return {
            "phase": state.current_phase.value,
            "status": state.status,
            "progress": state.progress,
            "message": state.message,
            "is_running": state.is_running,
            "is_paused": state.is_paused,
            "is_cancelled": state.is_cancelled,
        }
    
    def pause(self) -> Dict[str, Any]:
        """파이프라인 일시정지
        
        Returns:
            일시정지 결과
        """
        try:
            state = pipeline_controller.get_state()
            
            if not state.is_running:
                return {
                    "success": False,
                    "message": "파이프라인이 실행 중이 아닙니다",
                }
            
            if state.is_paused:
                return {
                    "success": False,
                    "message": "이미 일시정지 상태입니다",
                }
            
            pipeline_controller.pause()
            log_process("SERVICE", "PIPELINE", "파이프라인 일시정지 요청")
            
            return {
                "success": True,
                "message": "파이프라인이 일시정지되었습니다",
                "phase": state.current_phase.value,
            }
            
        except Exception as e:
            logger.error(f"파이프라인 일시정지 실패: {e}")
            raise
    
    def resume(self) -> Dict[str, Any]:
        """파이프라인 재개
        
        Returns:
            재개 결과
        """
        try:
            state = pipeline_controller.get_state()
            
            if not state.is_paused:
                return {
                    "success": False,
                    "message": "일시정지 상태가 아닙니다",
                }
            
            pipeline_controller.resume()
            log_process("SERVICE", "PIPELINE", "파이프라인 재개 요청")
            
            return {
                "success": True,
                "message": "파이프라인이 재개되었습니다",
                "phase": state.current_phase.value,
            }
            
        except Exception as e:
            logger.error(f"파이프라인 재개 실패: {e}")
            raise
    
    def cancel(self) -> Dict[str, Any]:
        """파이프라인 취소
        
        Returns:
            취소 결과
        """
        try:
            state = pipeline_controller.get_state()
            
            if not state.is_running and not state.is_paused:
                return {
                    "success": False,
                    "message": "파이프라인이 실행 중이 아닙니다",
                }
            
            pipeline_controller.cancel()
            log_process("SERVICE", "PIPELINE", "파이프라인 취소 요청")
            
            return {
                "success": True,
                "message": "파이프라인이 취소되었습니다",
            }
            
        except Exception as e:
            logger.error(f"파이프라인 취소 실패: {e}")
            raise
    
    def reset(self) -> Dict[str, Any]:
        """파이프라인 상태 초기화
        
        Returns:
            초기화 결과
        """
        try:
            pipeline_controller.reset()
            log_process("SERVICE", "PIPELINE", "파이프라인 상태 초기화")
            
            return {
                "success": True,
                "message": "파이프라인 상태가 초기화되었습니다",
            }
            
        except Exception as e:
            logger.error(f"파이프라인 초기화 실패: {e}")
            raise

