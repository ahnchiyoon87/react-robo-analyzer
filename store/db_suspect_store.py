"""DB 의심노드 저장소 (메모리 기반)

LLM 분석 결과 중 is_db_related=true인 노드를 메모리에 저장합니다.
Neo4j에는 저장하지 않고, React Framework에서 사용합니다.

특징:
- 세션 동안 메모리에 유지
- 벡터화 지원 (summary 기반 임베딩)
- 테이블 관계 추론의 입력 데이터
"""

import uuid
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional
from threading import Lock


@dataclass
class DbSuspectNode:
    """DB 의심노드 데이터 클래스
    
    LLM 분석 결과에서 is_db_related=true인 노드.
    """
    node_id: str
    file_name: str
    start_line: int
    end_line: int
    node_type: str  # SELECT, INSERT, UPDATE, DELETE, MERGE, etc.
    summary: str
    code: Optional[str] = None
    schema: Optional[str] = None  # 파일의 스키마 정보 (디렉토리 또는 DDL 기반)
    directory: Optional[str] = None  # 원본 디렉토리 경로
    tables: List[str] = field(default_factory=list)  # 식별된 테이블 목록
    columns: List[str] = field(default_factory=list)  # 식별된 컬럼 목록
    calls: List[str] = field(default_factory=list)  # 호출된 프로시저/함수
    vector: Optional[List[float]] = None  # 임베딩 벡터
    metadata: Dict[str, Any] = field(default_factory=dict)
    
    @classmethod
    def from_llm_result(
        cls,
        file_name: str,
        start_line: int,
        end_line: int,
        summary: str,
        node_type: str = "UNKNOWN",
        code: Optional[str] = None,
        calls: Optional[List[str]] = None,
        schema: Optional[str] = None,
        directory: Optional[str] = None,
        **kwargs,
    ) -> "DbSuspectNode":
        """LLM 분석 결과에서 생성"""
        return cls(
            node_id=str(uuid.uuid4()),
            file_name=file_name,
            start_line=start_line,
            end_line=end_line,
            node_type=node_type,
            summary=summary,
            code=code,
            schema=schema,
            directory=directory,
            calls=calls or [],
            metadata=kwargs,
        )
    
    def to_dict(self) -> Dict[str, Any]:
        """딕셔너리로 변환"""
        return {
            "node_id": self.node_id,
            "file_name": self.file_name,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "node_type": self.node_type,
            "summary": self.summary,
            "code": self.code,
            "schema": self.schema,
            "directory": self.directory,
            "tables": self.tables,
            "columns": self.columns,
            "calls": self.calls,
            "has_vector": self.vector is not None,
            "metadata": self.metadata,
        }


class DbSuspectStore:
    """DB 의심노드 메모리 저장소
    
    Thread-safe 구현.
    """
    
    def __init__(self):
        self._nodes: Dict[str, DbSuspectNode] = {}
        self._lock = Lock()
    
    def add_node(self, node: DbSuspectNode) -> str:
        """노드 추가
        
        Args:
            node: 추가할 노드
            
        Returns:
            노드 ID
        """
        with self._lock:
            self._nodes[node.node_id] = node
            return node.node_id
    
    def add_from_llm_result(
        self,
        file_name: str,
        start_line: int,
        end_line: int,
        summary: str,
        node_type: str = "UNKNOWN",
        code: Optional[str] = None,
        calls: Optional[List[str]] = None,
        schema: Optional[str] = None,
        directory: Optional[str] = None,
        **kwargs,
    ) -> str:
        """LLM 분석 결과에서 노드 추가
        
        Args:
            file_name: 소스 파일명
            start_line: 시작 라인
            end_line: 종료 라인
            summary: LLM 분석 요약
            node_type: 노드 타입 (SELECT, INSERT 등)
            code: 원본 코드
            calls: 호출된 프로시저/함수
            schema: 파일의 스키마 정보
            directory: 원본 디렉토리 경로
            **kwargs: 추가 메타데이터
            
        Returns:
            생성된 노드 ID
        """
        node = DbSuspectNode.from_llm_result(
            file_name=file_name,
            start_line=start_line,
            end_line=end_line,
            summary=summary,
            node_type=node_type,
            code=code,
            calls=calls,
            schema=schema,
            directory=directory,
            **kwargs,
        )
        return self.add_node(node)
    
    def get_node(self, node_id: str) -> Optional[DbSuspectNode]:
        """노드 조회"""
        with self._lock:
            return self._nodes.get(node_id)
    
    def get_all_nodes(self) -> List[DbSuspectNode]:
        """모든 노드 조회"""
        with self._lock:
            return list(self._nodes.values())
    
    def get_nodes_by_file(self, file_name: str) -> List[DbSuspectNode]:
        """파일별 노드 조회"""
        with self._lock:
            return [
                node for node in self._nodes.values()
                if node.file_name == file_name
            ]
    
    def get_nodes_without_vector(self) -> List[DbSuspectNode]:
        """벡터가 없는 노드 조회 (벡터화 대상)"""
        with self._lock:
            return [
                node for node in self._nodes.values()
                if node.vector is None and node.summary
            ]
    
    def update_vector(self, node_id: str, vector: List[float]) -> bool:
        """노드 벡터 업데이트
        
        Args:
            node_id: 노드 ID
            vector: 임베딩 벡터
            
        Returns:
            업데이트 성공 여부
        """
        with self._lock:
            node = self._nodes.get(node_id)
            if node:
                node.vector = vector
                return True
            return False
    
    def update_tables(self, node_id: str, tables: List[str]) -> bool:
        """노드 테이블 정보 업데이트
        
        Args:
            node_id: 노드 ID
            tables: 테이블 목록
            
        Returns:
            업데이트 성공 여부
        """
        with self._lock:
            node = self._nodes.get(node_id)
            if node:
                node.tables = tables
                return True
            return False
    
    def clear(self) -> int:
        """저장소 초기화
        
        Returns:
            삭제된 노드 수
        """
        with self._lock:
            count = len(self._nodes)
            self._nodes.clear()
            return count
    
    def count(self) -> int:
        """노드 수 조회"""
        with self._lock:
            return len(self._nodes)
    
    def get_stats(self) -> Dict[str, Any]:
        """통계 조회"""
        with self._lock:
            nodes = list(self._nodes.values())
            
            # 타입별 집계
            type_counts: Dict[str, int] = {}
            for node in nodes:
                t = node.node_type
                type_counts[t] = type_counts.get(t, 0) + 1
            
            # 파일별 집계
            file_counts: Dict[str, int] = {}
            for node in nodes:
                f = node.file_name
                file_counts[f] = file_counts.get(f, 0) + 1
            
            # 벡터화 현황
            vectorized = sum(1 for n in nodes if n.vector is not None)
            
            return {
                "total_nodes": len(nodes),
                "vectorized": vectorized,
                "not_vectorized": len(nodes) - vectorized,
                "by_type": type_counts,
                "by_file": file_counts,
            }


# 전역 저장소 인스턴스 (싱글톤)
db_suspect_store = DbSuspectStore()
