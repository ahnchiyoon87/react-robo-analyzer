"""기본 분석기 클래스

모든 분석기의 기본 클래스를 정의합니다.

⚠️ AnalysisConfig를 사용하여 설정을 전달합니다 (orchestrator 대체)
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Dict, List, Optional, TYPE_CHECKING

from clients.neo4j_client import Neo4jClient
from util.stream_utils import emit_message

if TYPE_CHECKING:
    from api.services.analysis_service import AnalysisConfig


@dataclass
class AnalysisStats:
    """분석 통계
    
    분석 과정에서 수집된 통계 정보를 저장합니다.
    """
    # 파일 처리 통계
    total_files: int = 0
    files_completed: int = 0
    files_failed: int = 0
    failed_files: List[Dict[str, str]] = field(default_factory=list)
    
    # DDL 처리 통계
    ddl_tables: int = 0
    ddl_columns: int = 0
    ddl_fks: int = 0
    
    # 노드/관계 생성 통계
    static_nodes_created: int = 0
    static_relationships_created: int = 0
    llm_nodes_created: int = 0
    llm_relationships_created: int = 0
    
    # LLM 처리 통계
    llm_batches_executed: int = 0
    llm_batches_failed: int = 0
    
    # 벡터라이징 통계
    tables_vectorized: int = 0
    columns_vectorized: int = 0
    documents_vectorized: int = 0
    
    # DB 의심노드 통계
    db_suspect_nodes: int = 0
    
    def add_ddl_result(self, tables: int, columns: int, fks: int) -> None:
        """DDL 처리 결과 추가"""
        self.ddl_tables += tables
        self.ddl_columns += columns
        self.ddl_fks += fks
    
    def add_graph_result(self, graph: Dict[str, Any], is_static: bool = True) -> None:
        """그래프 처리 결과 추가"""
        nodes = len(graph.get("Nodes", []))
        rels = len(graph.get("Relationships", []))
        
        if is_static:
            self.static_nodes_created += nodes
            self.static_relationships_created += rels
        else:
            self.llm_nodes_created += nodes
            self.llm_relationships_created += rels
    
    def mark_file_failed(self, file_name: str, reason: str) -> None:
        """파일 실패 기록"""
        self.files_failed += 1
        self.failed_files.append({"file": file_name, "reason": reason})
    
    def to_dict(self) -> Dict[str, Any]:
        """딕셔너리로 변환"""
        return {
            "files": {
                "total": self.total_files,
                "completed": self.files_completed,
                "failed": self.files_failed,
            },
            "ddl": {
                "tables": self.ddl_tables,
                "columns": self.ddl_columns,
                "fks": self.ddl_fks,
            },
            "nodes": {
                "static": self.static_nodes_created,
                "llm": self.llm_nodes_created,
            },
            "relationships": {
                "static": self.static_relationships_created,
                "llm": self.llm_relationships_created,
            },
            "llm_batches": {
                "executed": self.llm_batches_executed,
                "failed": self.llm_batches_failed,
            },
            "vectorized": {
                "tables": self.tables_vectorized,
                "columns": self.columns_vectorized,
                "documents": self.documents_vectorized,
            },
            "db_suspect_nodes": self.db_suspect_nodes,
        }


class BaseStreamingAnalyzer(ABC):
    """스트리밍 분석기 기본 클래스
    
    모든 분석기가 구현해야 하는 인터페이스를 정의합니다.
    """
    
    @property
    @abstractmethod
    def strategy_name(self) -> str:
        """분석 전략 이름"""
        pass
    
    @property
    @abstractmethod
    def strategy_emoji(self) -> str:
        """분석 전략 이모지"""
        pass
    
    @property
    @abstractmethod
    def file_type_description(self) -> str:
        """파일 타입 설명"""
        pass
    
    @abstractmethod
    async def run_pipeline(
        self,
        file_names: list[tuple[str, str]],
        client: Neo4jClient,
        config: Any,  # AnalysisConfig
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """분석 파이프라인 실행
        
        Args:
            file_names: (directory, filename) 튜플 리스트
            client: Neo4j 클라이언트
            config: 분석 설정 (AnalysisConfig)
            stats: 분석 통계 객체
            
        Yields:
            스트리밍 응답 바이트
        """
        pass
    
    @abstractmethod
    async def build_user_story_doc(
        self,
        client: Neo4jClient,
        config: Any,  # AnalysisConfig
    ) -> Optional[str]:
        """User Story 문서 생성
        
        Args:
            client: Neo4j 클라이언트
            config: 분석 설정 (AnalysisConfig)
            
        Returns:
            생성된 문서 내용 또는 None
        """
        pass
    
    # =========================================================================
    # 메인 엔트리포인트
    # =========================================================================
    
    async def analyze(
        self,
        file_names: list[tuple[str, str]],
        config: Any,  # AnalysisConfig
    ) -> AsyncGenerator[bytes, None]:
        """분석 실행 (메인 엔트리포인트)
        
        Args:
            file_names: (directory, filename) 튜플 리스트
            config: 분석 설정 (AnalysisConfig)
            
        Yields:
            NDJSON 스트림 데이터
        """
        stats = AnalysisStats(total_files=len(file_names))
        client = Neo4jClient()
        
        try:
            # 파이프라인 실행
            async for chunk in self.run_pipeline(file_names, client, config, stats):
                yield chunk
            
            # User Story 문서 생성 (Phase 7)
            doc = await self.build_user_story_doc(client, config)
            if doc:
                yield emit_message("")
                yield self.emit_separator()
                yield self.emit_phase_header(7, "📝 User Story 문서 생성")
                yield self.emit_separator()
                yield emit_message(f"   ✅ User Story 문서 생성 완료 ({len(doc)} chars)")
        finally:
            await client.close()
    
    # =========================================================================
    # 유틸리티 메서드 (공통)
    # =========================================================================
    
    def emit_separator(self) -> bytes:
        """구분선 출력"""
        return emit_message("=" * 60)
    
    def emit_phase_header(
        self,
        phase_num: int,
        title: str,
        subtitle: str = "",
    ) -> bytes:
        """Phase 헤더 출력"""
        if subtitle:
            return emit_message(f"[Phase {phase_num}] {title} ({subtitle})")
        return emit_message(f"[Phase {phase_num}] {title}")
    
    def emit_phase_complete(self, phase_num: int, summary: str) -> bytes:
        """Phase 완료 메시지 출력"""
        return emit_message(f"✅ Phase {phase_num} 완료: {summary}")
    
    def emit_file_start(self, idx: int, total: int, file_name: str) -> bytes:
        """파일 처리 시작 메시지"""
        return emit_message(f"📄 [{idx}/{total}] {file_name}")
    
    def emit_skip(self, reason: str) -> bytes:
        """건너뜀 메시지"""
        return emit_message(f"⏭️ {reason}")
    
    def emit_warning(self, message: str) -> bytes:
        """경고 메시지"""
        return emit_message(f"⚠️ {message}")

