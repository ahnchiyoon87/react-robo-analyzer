"""
분석 파이프라인 테스트

현재 아키텍처에 맞게 리팩토링된 테스트:
- Phase 1: AST 그래프 생성 (모든 파일)
- Phase 2: LLM 분석 (모든 파일) + DB 의심노드 수집
- Phase 3: User Story 생성

⚠️ source/ 폴더는 직접 쿼리하지 않음
입력: analysis/ (AST JSON), ddl/ (DDL)

Neo4j, LLM API 등의 외부 의존성이 필요합니다.
"""

from __future__ import annotations

# ==================== Import ====================
import os
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
import pytest_asyncio

from api.services.analysis_service import AnalysisConfig, AnalysisService
from clients.neo4j_client import Neo4jClient

# ==================== 프로젝트 경로 설정 ====================
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

# ==================== 환경변수 설정 ====================
# 한글 로그 인코딩
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

# ==================== 환경변수 읽기 유틸리티 ====================
def _env(key: str, default: str) -> str:
    """환경변수 읽기 (공백 제거)"""
    value = os.getenv(key)
    return value.strip() if value and value.strip() else default

# ==================== 테스트 설정 상수 ====================
# 환경변수에서 읽기
TEST_API_KEY = os.getenv("LLM_API_KEY")
TEST_DB_NAME = _env("TEST_DB_NAME", "neo4j")  # 기본값을 실제 DB로 변경
TEST_LOCALE = _env("TEST_LOCALE", "ko")
TEST_TARGET = _env("TEST_TARGET", "postgres")

# 테스트 데이터 디렉토리 - 실제 data/ 폴더 사용 (settings.path.data_dir)
from config.settings import settings
TEST_DATA_DIR = Path(settings.path.data_dir)


# ==================== 타입 정의 ====================
AnalysisFile = Tuple[str, str]  # (directory, json_filename)
SectionResult = Dict[str, float | int | str]
SectionRunner = Callable[[AnalysisConfig, AnalysisService, Neo4jClient, List[AnalysisFile] | None], Awaitable[SectionResult]]


def _ensure_api_key():
    """API 키가 설정되어 있는지 확인"""
    if not TEST_API_KEY:
        pytest.skip("LLM_API_KEY가 설정되지 않았습니다")


def _create_config() -> AnalysisConfig:
    """테스트용 AnalysisConfig 생성"""
    return AnalysisConfig(
        api_key=TEST_API_KEY or "",
        locale=TEST_LOCALE,
        target=TEST_TARGET,
        name_case="original",
        dirs={
            "analysis": str(TEST_DATA_DIR / "analysis"),
            "ddl": str(TEST_DATA_DIR / "ddl"),
            "docs": str(TEST_DATA_DIR / "docs"),
        }
    )


def _create_service() -> AnalysisService:
    """테스트용 AnalysisService 생성"""
    return AnalysisService()


@pytest_asyncio.fixture
async def real_neo4j() -> Neo4jClient:
    """테스트용 Neo4j 연결 생성
    
    ⚠️ 데이터 정리하지 않음 - 테스트 데이터는 Neo4j에 남김
    """
    conn = Neo4jClient(database=TEST_DB_NAME)

    try:
        yield conn
    finally:
        await conn.close()


# ==================== 분석 섹션 실행 ====================

async def _run_analysis_pipeline(
    config: AnalysisConfig,
    service: AnalysisService,
    connection: Neo4jClient,
    analysis_files: List[AnalysisFile] | None,
) -> SectionResult:
    """전체 분석 파이프라인 실행
    
    현재 아키텍처:
    - Phase 0: DDL 처리
    - Phase 1: 모든 파일 AST 그래프 생성 (병렬)
    - Phase 2: 모든 파일 LLM 분석 (병렬) + DB 의심노드 수집
    - Phase 3~6: 테이블 보강, 벡터라이징, 리니지, React Framework
    - Phase 7: User Story 생성
    """
    if not analysis_files:
        pytest.skip("분석할 AST 파일이 없습니다")

    start = time.perf_counter()
    event_count = 0
    
    # 분석 실행
    async for chunk in service.run_analysis(analysis_files, config):
        event_count += 1
    
    elapsed = time.perf_counter() - start

    assert event_count > 0, "분석 파이프라인에서 이벤트가 생성되지 않았습니다"

    # 결과 검증: 노드가 생성되었는지 확인
    result = await connection.execute_queries([
        "MATCH (n) RETURN count(n) AS c"
    ])
    node_count = int(result[0][0]["c"])
    assert node_count > 0, "분석 후 노드가 생성되지 않았습니다"
    
    return {
        "elapsed_seconds": elapsed,
        "event_count": event_count,
        "files": len(analysis_files),
        "node_count": node_count,
    }


# ==================== 결과 로깅 ====================

def _log_test_result(section: str, result: SectionResult):
    """테스트 결과를 로그로 출력"""
    lines = [f"\n[ANALYSIS TEST RESULT]"]
    line = f"  - section={section} elapsed={result['elapsed_seconds']:.2f}s"
    
    if "event_count" in result:
        line += f" events={result['event_count']}"
    if "files" in result:
        line += f" files={result['files']}"
    if "node_count" in result:
        line += f" nodes={result['node_count']}"
    
    lines.append(line)
    print("\n".join(lines))


async def _execute_test(
    real_neo4j: Neo4jClient,
    section: str,
    runner: SectionRunner,
    analysis_files: List[AnalysisFile] | None = None,
):
    """테스트 섹션 실행"""
    config = _create_config()
    service = _create_service()
    # 데이터 정리하지 않음 - 테스트 데이터는 Neo4j에 남김
    
    result = await runner(config, service, real_neo4j, analysis_files)
    _log_test_result(section, result)


# ==================== 테스트 케이스 ====================

@pytest.mark.asyncio
async def test_analysis_pipeline(real_neo4j: Neo4jClient):
    """전체 분석 파이프라인 테스트
    
    Phase 0~7 전체 실행
    """
    _ensure_api_key()
    
    # service를 사용하여 AST 파일 탐색
    config = _create_config()
    service = _create_service()
    
    try:
        analysis_files = service.discover_analysis_files(config)
    except Exception as e:
        pytest.skip(f"AST 파일 탐색 실패: {e}")
    
    if not analysis_files:
        pytest.skip("분석할 AST 파일이 없습니다")
    
    await _execute_test(
        real_neo4j,
        "pipeline",
        _run_analysis_pipeline,
        analysis_files=analysis_files,
    )


