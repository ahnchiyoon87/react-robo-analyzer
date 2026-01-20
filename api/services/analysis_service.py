"""분석 서비스

코드 분석 관련 비즈니스 로직.

⚠️ 입력 소스 (source/ 폴더는 직접 쿼리하지 않음):
- analysis/: AST JSON 파일 (파서가 생성한 결과)
- ddl/: DDL 파일 (정적 파서로 처리)
- docs/: 비정형 문서
"""

import os
import shutil
import logging
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List, Tuple, AsyncGenerator

from fastapi import HTTPException, Request

from clients.neo4j_client import Neo4jClient
from clients.llm_client import get_llm
from config.settings import settings
from util.utility_tool import log_process


logger = logging.getLogger(__name__)


# =============================================================================
# 분석 설정 (orchestrator 대체)
# =============================================================================

@dataclass
class AnalysisConfig:
    """분석 설정
    
    unified_analyzer에 전달되는 설정 객체.
    orchestrator를 대체합니다.
    """
    api_key: str
    locale: str = "ko"
    target: str = ""
    name_case: str = "original"
    dirs: Dict[str, str] = field(default_factory=dict)
    
    def __post_init__(self):
        """디렉토리 경로 초기화"""
        if not self.dirs:
            self.dirs = {
                "analysis": os.path.join(settings.path.data_dir, "analysis"),
                "ddl": os.path.join(settings.path.data_dir, "ddl"),
                "docs": os.path.join(settings.path.data_dir, "docs"),
            }


# =============================================================================
# 요청 파싱 헬퍼
# =============================================================================

def extract_api_key(request: Request, missing_status: int = 401) -> str:
    """API 키 추출 (헤더 → 환경 변수 순서로 폴백)"""
    api_key = (
        request.headers.get("OpenAI-Api-Key") or
        request.headers.get("Anthropic-Api-Key")
    )
    
    if not api_key:
        api_key = settings.llm.api_key
    
    if not api_key:
        raise HTTPException(missing_status, "API 키 누락: OpenAI-Api-Key 헤더 또는 LLM_API_KEY 환경변수 필요")
    return api_key


def extract_locale(request: Request) -> str:
    """Accept-Language 헤더에서 로케일 추출"""
    return request.headers.get("Accept-Language", "ko")


async def create_analysis_config(
    request: Request,
    body: dict,
    validate_key: bool = True,
) -> AnalysisConfig:
    """요청에서 AnalysisConfig 생성
    
    Args:
        request: FastAPI Request
        body: 요청 본문
        validate_key: API 키 검증 여부
        
    Returns:
        AnalysisConfig 객체
    """
    api_key = extract_api_key(request)
    
    config = AnalysisConfig(
        api_key=api_key,
        locale=extract_locale(request),
        target=(body.get("target") or "").strip().lower(),
        name_case=(body.get("nameCase") or "original").strip().lower(),
    )
    
    if validate_key:
        await validate_api_key(api_key)
    
    return config


async def validate_api_key(api_key: str) -> None:
    """API 키 유효성 검증"""
    try:
        llm = get_llm(api_key=api_key)
        if not llm.invoke("ping"):
            raise HTTPException(401, "API 키 검증 실패")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("API 키 검증 실패: %s", e)
        raise HTTPException(401, f"API 키 검증 실패: {type(e).__name__}: {e}")


class AnalysisService:
    """분석 서비스
    
    코드 분석 관련 비즈니스 로직을 담당합니다.
    """
    
    def __init__(self, client: Optional[Neo4jClient] = None):
        self.client = client
    
    # -------------------------------------------------------------------------
    # 파일 탐색 (analysis/ 폴더만 - source/ 폴더는 직접 쿼리하지 않음)
    # -------------------------------------------------------------------------
    
    def discover_analysis_files(
        self,
        config: Optional[AnalysisConfig] = None,
    ) -> List[Tuple[str, str]]:
        """analysis/ 디렉토리에서 AST JSON 파일 목록 탐색
        
        ⚠️ source/ 폴더는 직접 쿼리하지 않음
        
        Args:
            config: 분석 설정 (None이면 기본 경로 사용)
            
        Returns:
            [(directory, json_filename), ...] 형태의 파일 목록
        """
        analysis_dir = (
            config.dirs.get("analysis") if config 
            else os.path.join(settings.path.data_dir, "analysis")
        )
        
        if not analysis_dir or not os.path.isdir(analysis_dir):
            logger.info("analysis 디렉토리 없음 (DDL만 있는 경우일 수 있음): %s", analysis_dir)
            return []
        
        result = []
        
        for root, _, files in os.walk(analysis_dir):
            rel_dir = os.path.relpath(root, analysis_dir)
            directory = "" if rel_dir == "." else rel_dir
            
            for file_name in files:
                if file_name.endswith('.json'):
                    result.append((directory, file_name))
        
        result.sort()
        logger.info("분석 가능 AST 파일: %d개", len(result))
        return result
    
    def has_ddl_files(self, config: Optional[AnalysisConfig] = None) -> bool:
        """DDL 디렉토리에 파일이 있는지 확인"""
        ddl_dir = (
            config.dirs.get("ddl") if config 
            else os.path.join(settings.path.data_dir, "ddl")
        )
        
        if not ddl_dir or not os.path.isdir(ddl_dir):
            return False
        
        for _, _, files in os.walk(ddl_dir):
            if files:
                return True
        return False
    
    def has_docs_files(self, config: Optional[AnalysisConfig] = None) -> bool:
        """docs 디렉토리에 파일이 있는지 확인"""
        docs_dir = (
            config.dirs.get("docs") if config 
            else os.path.join(settings.path.data_dir, "docs")
        )
        
        if not docs_dir or not os.path.isdir(docs_dir):
            return False
        
        for _, _, files in os.walk(docs_dir):
            if files:
                return True
        return False
    
    # -------------------------------------------------------------------------
    # 분석 실행
    # -------------------------------------------------------------------------
    
    async def run_analysis(
        self,
        file_names: List[Tuple[str, str]],
        config: AnalysisConfig,
    ) -> AsyncGenerator[bytes, None]:
        """분석 파이프라인 실행
        
        Args:
            file_names: [(directory, file_name), ...] 튜플 리스트
            config: 분석 설정
            
        Yields:
            NDJSON 스트림 데이터
        """
        from analyzer.core.unified_analyzer import UnifiedAnalyzer
        
        analyzer = UnifiedAnalyzer()
        async for chunk in analyzer.analyze(file_names=file_names, config=config):
            yield chunk
    
    # -------------------------------------------------------------------------
    # 데이터 정리
    # -------------------------------------------------------------------------
    
    async def cleanup_neo4j_data(self) -> None:
        """Neo4j 그래프 데이터 삭제 (파일 시스템 유지)"""
        client = self.client or Neo4jClient()
        close_after = self.client is None
        
        try:
            await client.execute_queries([
                "MATCH (__cy_n__) DETACH DELETE __cy_n__"
            ])
            logger.info("Neo4j 데이터 삭제 완료")
        except Exception as e:
            logger.error("Neo4j 데이터 삭제 오류: %s", e)
            raise RuntimeError(f"Neo4j 데이터 삭제 오류: {e}")
        finally:
            if close_after:
                await client.close()
    
    async def cleanup_all_data(self, include_files: bool = True) -> None:
        """데이터 전체 삭제
        
        Args:
            include_files: True면 파일 시스템도 함께 삭제
        """
        client = self.client or Neo4jClient()
        close_after = self.client is None
        
        try:
            if include_files:
                dir_path = settings.path.data_dir
                if os.path.exists(dir_path):
                    shutil.rmtree(dir_path)
                    os.makedirs(dir_path)
                    logger.info("디렉토리 초기화: %s", dir_path)
            
            await client.execute_queries([
                "MATCH (__cy_n__) DETACH DELETE __cy_n__"
            ])
            logger.info("Neo4j 데이터 삭제 완료")
        except Exception as e:
            logger.error("데이터 삭제 오류: %s", e)
            raise RuntimeError(f"데이터 삭제 오류: {e}")
        finally:
            if close_after:
                await client.close()
    
    # -------------------------------------------------------------------------
    # 통계 조회
    # -------------------------------------------------------------------------
    
    async def get_analysis_stats(self) -> Dict[str, Any]:
        """분석 통계 조회
        
        Returns:
            분석 통계 정보
        """
        query = """
            MATCH (n)
            WITH labels(n)[0] AS label, count(n) AS cnt
            RETURN label, cnt
            ORDER BY cnt DESC
        """
        
        try:
            results = await self.client.execute_queries([query])
            stats = {r['label']: r['cnt'] for r in results[0]} if results and results[0] else {}
            
            # 주요 노드 타입 집계
            return {
                "total_nodes": sum(stats.values()),
                "procedures": stats.get("PROCEDURE", 0) + stats.get("FUNCTION", 0),
                "tables": stats.get("Table", 0),
                "columns": stats.get("Column", 0),
                "classes": stats.get("CLASS", 0) + stats.get("INTERFACE", 0),
                "statements": (
                    stats.get("SELECT", 0) +
                    stats.get("INSERT", 0) +
                    stats.get("UPDATE", 0) +
                    stats.get("DELETE", 0) +
                    stats.get("MERGE", 0)
                ),
                "by_label": stats,
            }
        except Exception as e:
            logger.error(f"통계 조회 실패: {e}")
            return {"error": str(e)}
    
    async def clear_database(self) -> Dict[str, Any]:
        """데이터베이스 초기화
        
        Returns:
            삭제 결과
        """
        queries = [
            "MATCH (n) DETACH DELETE n",
        ]
        
        try:
            await self.client.execute_queries(queries)
            log_process("SERVICE", "ANALYSIS", "데이터베이스 초기화 완료")
            return {"status": "success", "message": "Database cleared"}
        except Exception as e:
            logger.error(f"데이터베이스 초기화 실패: {e}")
            raise

