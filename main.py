"""ROBO Analyzer 메인 애플리케이션

FastAPI 기반 소스 코드 분석 서버.

시작 방법:
    uvicorn main:app --host 0.0.0.0 --port 5502 --reload
"""

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.routers import (
    analysis_router,
    graph_router,
    lineage_router,
    pipeline_router,
    schema_router,
    dw_router,
    glossary_router,
)
from config.settings import settings
from util.logger import setup_logging, get_logger


# 로깅 초기화
setup_logging()
logger = get_logger(__name__)


# =============================================================================
# FastAPI 앱 설정
# =============================================================================

app = FastAPI(
    title="ROBO Analyzer",
    description="소스 코드 분석 및 Neo4j 그래프 변환 서비스",
    version="2.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS 미들웨어
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 라우터 등록
app.include_router(analysis_router)
app.include_router(graph_router)
app.include_router(lineage_router)
app.include_router(pipeline_router)
app.include_router(schema_router)
app.include_router(dw_router)
app.include_router(glossary_router)


# =============================================================================
# 예외 핸들러 - 표준 Python 예외 사용
# =============================================================================

@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    """값 오류 처리 (잘못된 입력 등)"""
    return JSONResponse(
        status_code=400,
        content={
            "detail": str(exc),
            "error_type": "ValueError",
        }
    )


@app.exception_handler(RuntimeError)
async def runtime_error_handler(request: Request, exc: RuntimeError):
    """런타임 오류 처리 (LLM, Neo4j 등)"""
    return JSONResponse(
        status_code=503,
        content={
            "detail": str(exc),
            "error_type": "RuntimeError",
        }
    )


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    """일반 예외 처리"""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            "detail": str(exc),
            "error_type": exc.__class__.__name__,
        }
    )


# =============================================================================
# 헬스체크 및 유틸리티 엔드포인트
# =============================================================================

@app.get("/")
async def health_check():
    """헬스체크 엔드포인트"""
    return {"status": "ok", "service": "robo-analyzer", "version": "2.0.0"}


@app.get("/health")
async def health():
    """상세 헬스체크"""
    return {
        "status": "healthy",
        "service": "robo-analyzer",
        "version": "2.0.0",
        "config": {
            "file_concurrency": settings.concurrency.file_concurrency,
            "max_concurrency": settings.concurrency.max_concurrency,
        },
    }


# =============================================================================
# 서버 시작
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    
    logger.info("ROBO Analyzer starting on %s:%d", settings.host, settings.port)
    uvicorn.run(
        "main:app",
        host=settings.host,
        port=settings.port,
        reload=True,
    )
