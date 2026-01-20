"""분석 API 라우터

코드 분석, 파일 타입 감지, 그래프 조회 관련 API 엔드포인트.
"""

import logging
from typing import List

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from api.services.analysis_service import (
    AnalysisService,
    AnalysisConfig,
    create_analysis_config,
)
from clients.neo4j_client import Neo4jClient
from config.settings import settings
from util.stream_utils import build_error_body, stream_with_error_boundary
from util.file_type_detector import detect_batch_file_types


router = APIRouter(prefix=settings.api_prefix, tags=["analysis"])
logger = logging.getLogger(__name__)

# 서비스 인스턴스
_service = AnalysisService()


# =============================================================================
# 요청/응답 모델
# =============================================================================

class FileContent(BaseModel):
    """파일 내용"""
    fileName: str
    content: str


class DetectTypesRequest(BaseModel):
    """파일 타입 감지 요청"""
    files: List[FileContent]


# =============================================================================
# 파일 타입 감지 API
# =============================================================================

@router.post("/detect-types/")
async def detect_file_types(request: DetectTypesRequest):
    """파일 내용을 분석하여 소스 코드 타입 자동 감지
    
    Request Body:
        files: [{ fileName: string, content: string }, ...]
    
    Response: JSON
        files: [{ fileName, fileType, confidence, details, suggestedStrategy, suggestedTarget }, ...]
        summary: {
            total: int,
            byType: { java: 5, oracle_sp: 3, ... },
            suggestedStrategy: "framework" | "dbms",
            suggestedTarget: "java" | "oracle" | "postgresql" | "python"
        }
    """
    logger.info("[API] 파일 타입 감지 요청 | files=%d", len(request.files))
    
    try:
        files_data = [(f.fileName, f.content) for f in request.files]
        result = detect_batch_file_types(files_data)
        
        logger.info(
            "[API] 파일 타입 감지 완료 | total=%d | strategy=%s | target=%s",
            result["summary"]["total"],
            result["summary"]["suggestedStrategy"],
            result["summary"]["suggestedTarget"],
        )
        
        return result
    except Exception as e:
        logger.error("[API] 파일 타입 감지 실패 | error=%s", e)
        raise HTTPException(500, f"파일 타입 감지 실패: {e}")


# =============================================================================
# 분석 API
# =============================================================================

@router.post("/analyze/")
async def analyze_source_code(request: Request):
    """AST JSON 파일을 분석하여 Neo4j 그래프 데이터 생성
    
    ⚠️ source/ 폴더는 직접 쿼리하지 않음
    입력: analysis/ (AST JSON), ddl/ (DDL), docs/ (비정형 문서)
    
    Request Headers:
        OpenAI-Api-Key: LLM API 키 (필수)
        Accept-Language: 출력 언어 (기본: ko)
    
    Request Body:
        target: "oracle" | "postgres" | ... (기본값: postgres)
        nameCase: "original" | "uppercase" | "lowercase"
    
    Response: NDJSON 스트림
    """
    body = await request.json()
    config = await create_analysis_config(request, body)
    
    # analysis/ 폴더에서 AST JSON 파일 탐색
    file_names = _service.discover_analysis_files(config)
    has_ddl = _service.has_ddl_files(config)
    
    # AST 파일도 없고 DDL도 없으면 오류
    if not file_names and not has_ddl:
        raise HTTPException(400, "분석할 AST 파일 또는 DDL이 없습니다. (analysis/, ddl/ 폴더 확인)")

    logger.info(
        "[API] 분석 시작 | target=%s | ast_files=%d | has_ddl=%s",
        config.target or "auto",
        len(file_names),
        has_ddl,
    )

    return StreamingResponse(
        stream_with_error_boundary(_service.run_analysis(file_names, config)),
        media_type="application/x-ndjson",
    )


@router.get("/check-data/")
async def check_existing_data(request: Request):
    """Neo4j에 기존 데이터 존재 여부 확인
    
    Response: JSON
        hasData: bool - 기존 데이터 존재 여부
        nodeCount: int - 노드 개수
    """
    logger.info("[API] 데이터 존재 확인 요청")

    client = Neo4jClient()
    try:
        result = await client.execute_queries([
            "MATCH (__cy_n__) RETURN count(__cy_n__) as count"
        ])
        node_count = result[0][0]["count"] if result and result[0] else 0
        
        return {
            "hasData": node_count > 0,
            "nodeCount": node_count
        }
    except Exception as e:
        logger.error("[API] 데이터 확인 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.delete("/delete/")
async def delete_user_data(request: Request, include_files: bool = False):
    """사용자 데이터 삭제
    
    기본적으로 Neo4j 그래프 데이터만 삭제하고 파일은 유지합니다.
    파일도 함께 삭제하려면 include_files=true 파라미터를 전달하세요.
    
    Query Params:
        include_files: 파일 시스템도 삭제할지 여부 (기본값: false)
    """
    logger.info("[API] 데이터 삭제 요청 | include_files=%s", include_files)

    try:
        if include_files:
            await _service.cleanup_all_data(include_files=True)
            logger.info("[API] 전체 데이터 삭제 완료 (파일 포함)")
            return {"message": "모든 데이터(파일 + Neo4j)가 삭제되었습니다."}
        else:
            await _service.cleanup_neo4j_data()
            logger.info("[API] Neo4j 데이터만 삭제 완료")
            return {"message": "Neo4j 그래프 데이터가 삭제되었습니다. (파일은 유지됨)"}
    except Exception as e:
        logger.error("[API] 데이터 삭제 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
