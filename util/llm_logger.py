"""LLM 입출력 로거

LLM API 호출의 입출력을 JSON 형식으로 저장합니다.
디버깅 및 분석 품질 개선에 활용됩니다.
"""

import json
import os
from datetime import datetime
from typing import Any, Dict, Optional
from pathlib import Path
import logging

from config.settings import settings


logger = logging.getLogger(__name__)


class LlmPromptLogger:
    """LLM 프롬프트 로거
    
    LLM API 호출의 입출력을 JSON 파일로 저장합니다.
    
    저장 경로: logs/llm_prompts/{date}/{timestamp}_{rule_name}.json
    """
    
    def __init__(self, log_dir: Optional[str] = None):
        self._log_dir = log_dir or os.path.join(
            settings.path.base_dir,
            "logs",
            "llm_prompts"
        )
        self._enabled = True
    
    @property
    def enabled(self) -> bool:
        return self._enabled
    
    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = value
    
    def _ensure_dir(self) -> str:
        """로그 디렉토리 생성 및 경로 반환"""
        today = datetime.now().strftime("%Y-%m-%d")
        dir_path = os.path.join(self._log_dir, today)
        os.makedirs(dir_path, exist_ok=True)
        return dir_path
    
    def _generate_filename(self, rule_name: str) -> str:
        """로그 파일명 생성"""
        timestamp = datetime.now().strftime("%H%M%S_%f")
        return f"{timestamp}_{rule_name}.json"
    
    def log_prompt(
        self,
        rule_name: str,
        prompt: str,
        response: Optional[str] = None,
        parsed_response: Optional[Dict[str, Any]] = None,
        model: str = "",
        tokens_input: int = 0,
        tokens_output: int = 0,
        duration_ms: int = 0,
        error: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """LLM 프롬프트 및 응답 로깅
        
        Args:
            rule_name: 규칙 이름 (예: analysis, summary, user_story)
            prompt: 입력 프롬프트
            response: 원본 응답 텍스트
            parsed_response: 파싱된 응답 (JSON)
            model: 사용된 모델명
            tokens_input: 입력 토큰 수
            tokens_output: 출력 토큰 수
            duration_ms: 처리 시간 (밀리초)
            error: 오류 메시지 (있는 경우)
            metadata: 추가 메타데이터
            
        Returns:
            저장된 파일 경로 (비활성화 시 None)
        """
        if not self._enabled:
            return None
        
        try:
            log_data = {
                "timestamp": datetime.now().isoformat(),
                "rule_name": rule_name,
                "model": model,
                "prompt": prompt,
                "response": response,
                "parsed_response": parsed_response,
                "tokens": {
                    "input": tokens_input,
                    "output": tokens_output,
                    "total": tokens_input + tokens_output,
                },
                "duration_ms": duration_ms,
                "error": error,
                "metadata": metadata or {},
            }
            
            dir_path = self._ensure_dir()
            filename = self._generate_filename(rule_name)
            file_path = os.path.join(dir_path, filename)
            
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(log_data, f, ensure_ascii=False, indent=2)
            
            return file_path
            
        except Exception as e:
            logger.warning(f"LLM 로그 저장 실패: {e}")
            return None
    
    def log_batch(
        self,
        rule_name: str,
        batch_id: int,
        items: list[Dict[str, Any]],
        total_batches: int = 0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """배치 처리 로깅
        
        Args:
            rule_name: 규칙 이름
            batch_id: 배치 번호
            items: 배치 항목들 (각각 prompt, response 포함)
            total_batches: 전체 배치 수
            metadata: 추가 메타데이터
            
        Returns:
            저장된 파일 경로
        """
        if not self._enabled:
            return None
        
        try:
            log_data = {
                "timestamp": datetime.now().isoformat(),
                "rule_name": rule_name,
                "batch_info": {
                    "batch_id": batch_id,
                    "total_batches": total_batches,
                    "item_count": len(items),
                },
                "items": items,
                "metadata": metadata or {},
            }
            
            dir_path = self._ensure_dir()
            filename = f"{datetime.now().strftime('%H%M%S')}_{rule_name}_batch{batch_id}.json"
            file_path = os.path.join(dir_path, filename)
            
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(log_data, f, ensure_ascii=False, indent=2)
            
            return file_path
            
        except Exception as e:
            logger.warning(f"배치 로그 저장 실패: {e}")
            return None
    
    def get_logs(
        self,
        date: Optional[str] = None,
        rule_name: Optional[str] = None,
        limit: int = 100,
    ) -> list[Dict[str, Any]]:
        """로그 조회
        
        Args:
            date: 날짜 (YYYY-MM-DD, 없으면 오늘)
            rule_name: 규칙 필터
            limit: 결과 제한
            
        Returns:
            로그 목록
        """
        target_date = date or datetime.now().strftime("%Y-%m-%d")
        dir_path = os.path.join(self._log_dir, target_date)
        
        if not os.path.isdir(dir_path):
            return []
        
        logs = []
        files = sorted(os.listdir(dir_path), reverse=True)[:limit]
        
        for filename in files:
            if rule_name and rule_name not in filename:
                continue
            
            file_path = os.path.join(dir_path, filename)
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    log_data = json.load(f)
                    log_data["_file"] = filename
                    logs.append(log_data)
            except Exception:
                continue
        
        return logs
    
    def get_stats(self, date: Optional[str] = None) -> Dict[str, Any]:
        """로그 통계 조회
        
        Args:
            date: 날짜 (YYYY-MM-DD, 없으면 오늘)
            
        Returns:
            통계 정보
        """
        logs = self.get_logs(date, limit=10000)
        
        if not logs:
            return {
                "total_calls": 0,
                "by_rule": {},
                "total_tokens": 0,
                "errors": 0,
            }
        
        by_rule: Dict[str, int] = {}
        total_tokens = 0
        errors = 0
        
        for log in logs:
            rule = log.get("rule_name", "unknown")
            by_rule[rule] = by_rule.get(rule, 0) + 1
            
            tokens = log.get("tokens", {})
            total_tokens += tokens.get("total", 0)
            
            if log.get("error"):
                errors += 1
        
        return {
            "total_calls": len(logs),
            "by_rule": by_rule,
            "total_tokens": total_tokens,
            "errors": errors,
        }


# 전역 로거 인스턴스
llm_logger = LlmPromptLogger()

