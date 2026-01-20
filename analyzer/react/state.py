"""React Framework 세션 상태 관리

ReAct Agent의 세션 상태를 관리합니다.
neo4j-text2sql의 ReactSessionState를 참고하되, DB 의심노드 분석에 맞게 변경.
"""

import base64
import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from store.db_suspect_store import DbSuspectNode


class MetadataParseError(Exception):
    """LLM이 반환한 metadata XML 파싱 실패"""


@dataclass
class ReactMetadata:
    """수집된 메타데이터"""
    identified_tables: List[Dict[str, Any]] = field(default_factory=list)
    identified_columns: List[Dict[str, Any]] = field(default_factory=list)
    identified_relationships: List[Dict[str, Any]] = field(default_factory=list)
    
    def __post_init__(self) -> None:
        self._normalize_entries()
    
    def _normalize_entries(self) -> None:
        """엔트리 정규화"""
        self._normalize_table_entries(self.identified_tables)
        self._ensure_schema_field(self.identified_columns)
    
    @staticmethod
    def _normalize_table_entries(entries: List[Dict[str, Any]]) -> None:
        """테이블 엔트리 정규화"""
        for entry in entries:
            entry["description"] = (entry.get("description") or "").strip()
            entry["schema"] = (entry.get("schema") or "").strip()
            entry["confidence"] = (entry.get("confidence") or "medium").strip()
    
    @staticmethod
    def _ensure_schema_field(entries: List[Dict[str, Any]]) -> None:
        """스키마 필드 보장"""
        for entry in entries:
            entry["schema"] = (entry.get("schema") or "").strip()
    
    def update_from_xml(self, metadata_xml: str) -> None:
        """XML에서 메타데이터 업데이트"""
        if not metadata_xml.strip():
            return
        
        try:
            element = ET.fromstring(metadata_xml)
        except ET.ParseError as exc:
            raise MetadataParseError(f"Failed to parse metadata XML: {exc}") from exc
        
        self._normalize_entries()
        self._extend_collection(
            element.find("identified_tables"),
            self.identified_tables,
            ["schema", "name", "confidence", "source", "description"],
        )
        self._extend_collection(
            element.find("identified_columns"),
            self.identified_columns,
            ["schema", "table", "name", "data_type"],
        )
        self._extend_collection(
            element.find("identified_relationships"),
            self.identified_relationships,
            ["type", "source_table", "target_table", "confidence"],
        )
    
    def to_xml(self) -> str:
        """XML로 변환"""
        root = ET.Element("collected_metadata")
        self._append_collection(root, "identified_tables", "table", self.identified_tables)
        self._append_collection(root, "identified_columns", "column", self.identified_columns)
        self._append_collection(root, "identified_relationships", "relationship", self.identified_relationships)
        return ET.tostring(root, encoding="unicode")
    
    def to_dict(self) -> Dict[str, Any]:
        """딕셔너리로 변환"""
        return {
            "identified_tables": self.identified_tables,
            "identified_columns": self.identified_columns,
            "identified_relationships": self.identified_relationships,
        }
    
    def has_table(self, table_name: str, schema: Optional[str] = None) -> bool:
        """테이블이 이미 식별되었는지 확인"""
        normalized_name = self._normalize_value(table_name)
        if not normalized_name:
            return False
        normalized_schema = (
            self._normalize_value(schema) if schema is not None else None
        )
        for entry in self.identified_tables:
            if self._normalize_value(entry.get("name")) != normalized_name:
                continue
            if normalized_schema is None:
                return True
            if self._normalize_value(entry.get("schema")) == normalized_schema:
                return True
        return False
    
    @staticmethod
    def _normalize_value(value: Optional[str]) -> str:
        """값 정규화"""
        return (value or "").strip().lower()
    
    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ReactMetadata":
        """딕셔너리에서 생성"""
        if not data:
            return cls()
        return cls(
            identified_tables=data.get("identified_tables", []),
            identified_columns=data.get("identified_columns", []),
            identified_relationships=data.get("identified_relationships", []),
        )
    
    @staticmethod
    def _extend_collection(
        parent: Optional[ET.Element],
        target: List[Dict[str, Any]],
        fields: List[str],
    ) -> None:
        """컬렉션 확장"""
        if parent is None:
            return
        for child in list(parent):
            entry: Dict[str, Any] = {}
            for field_name in fields:
                entry[field_name] = (child.findtext(field_name) or "").strip()
            if any(entry.values()):
                target.append(entry)
    
    @staticmethod
    def _append_collection(
        root: ET.Element,
        collection_tag: str,
        item_tag: str,
        items: List[Dict[str, Any]],
    ) -> None:
        """컬렉션 추가"""
        collection_el = ET.SubElement(root, collection_tag)
        for item in items:
            item_el = ET.SubElement(collection_el, item_tag)
            for key, value in item.items():
                child = ET.SubElement(item_el, key)
                child.text = str(value)


@dataclass
class ReactSessionState:
    """React 세션 상태 (DB 의심노드 분석용)"""
    db_suspect_node: DbSuspectNode
    remaining_tool_calls: int
    current_tool_result: str = "<tool_result/>"
    previous_reasonings: List[Dict[str, Any]] = field(default_factory=list)
    metadata: ReactMetadata = field(default_factory=ReactMetadata)
    iteration: int = 0
    
    def to_dict(self) -> Dict[str, Any]:
        """딕셔너리로 변환"""
        return {
            "db_suspect_node": self.db_suspect_node.to_dict(),
            "remaining_tool_calls": self.remaining_tool_calls,
            "current_tool_result": self.current_tool_result,
            "previous_reasonings": self.previous_reasonings,
            "metadata": self.metadata.to_dict(),
            "iteration": self.iteration,
        }
    
    def add_previous_reasoning(self, step: int, reasoning: str, limit: int) -> None:
        """이전 추론 추가"""
        reasoning_text = (reasoning or "").strip()
        if limit <= 0:
            self.previous_reasonings.clear()
            return
        if not reasoning_text:
            return
        try:
            step_value = int(step)
        except (TypeError, ValueError):
            step_value = 0
        self.previous_reasonings.append({"step": step_value, "reasoning": reasoning_text})
        overflow = len(self.previous_reasonings) - limit
        if overflow > 0:
            del self.previous_reasonings[:overflow]
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ReactSessionState":
        """딕셔너리에서 생성"""
        from store.db_suspect_store import DbSuspectNode
        
        node_data = data.get("db_suspect_node", {})
        node = DbSuspectNode(
            node_id=node_data.get("node_id", ""),
            file_name=node_data.get("file_name", ""),
            start_line=node_data.get("start_line", 0),
            end_line=node_data.get("end_line", 0),
            node_type=node_data.get("node_type", "UNKNOWN"),
            summary=node_data.get("summary", ""),
            code=node_data.get("code"),
            schema=node_data.get("schema"),
            directory=node_data.get("directory"),
            tables=node_data.get("tables", []),
            columns=node_data.get("columns", []),
            calls=node_data.get("calls", []),
            metadata=node_data.get("metadata", {}),
        )
        
        metadata = ReactMetadata.from_dict(data.get("metadata"))
        previous_reasonings = cls._extract_previous_reasonings(data)
        
        return cls(
            db_suspect_node=node,
            remaining_tool_calls=data["remaining_tool_calls"],
            current_tool_result=data.get("current_tool_result", "<tool_result/>"),
            previous_reasonings=previous_reasonings,
            metadata=metadata,
            iteration=data.get("iteration", 0),
        )
    
    @staticmethod
    def _extract_previous_reasonings(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """이전 추론 추출"""
        entries = data.get("previous_reasonings")
        normalized: List[Dict[str, Any]] = []
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                reasoning_text = str(entry.get("reasoning", "")).strip()
                if not reasoning_text:
                    continue
                step_raw = entry.get("step")
                try:
                    step_value = int(step_raw)
                except (TypeError, ValueError):
                    step_value = 0
                normalized.append({"step": step_value, "reasoning": reasoning_text})
        return normalized if normalized else []
    
    @classmethod
    def new(
        cls,
        db_suspect_node: DbSuspectNode,
        remaining_tool_calls: int = 15,
    ) -> "ReactSessionState":
        """새 세션 상태 생성"""
        return cls(
            db_suspect_node=db_suspect_node,
            remaining_tool_calls=remaining_tool_calls,
            current_tool_result="<tool_result/>",
            previous_reasonings=[],
            metadata=ReactMetadata(),
            iteration=0,
        )


# 기존 ReactState는 호환성을 위해 유지
from enum import Enum


class ReactPhase(Enum):
    """React 처리 단계"""
    IDLE = "idle"
    COLLECTING = "collecting"
    ANALYZING = "analyzing"
    GENERATING = "generating"
    EXECUTING = "executing"
    COMPLETED = "completed"
    ERROR = "error"


@dataclass
class TableRelation:
    """테이블 관계 정보"""
    source_table: str
    target_table: str
    relation_type: str
    source_column: Optional[str] = None
    target_column: Optional[str] = None
    target_schema: Optional[str] = None
    confidence: float = 1.0
    source_node_id: Optional[str] = None
    
    def to_cypher_params(self) -> Dict[str, Any]:
        """Cypher 파라미터로 변환"""
        return {
            "source_table": self.source_table,
            "target_table": self.target_table,
            "relation_type": self.relation_type,
            "source_column": self.source_column or "",
            "target_column": self.target_column or "",
            "target_schema": self.target_schema or "public",
            "confidence": self.confidence,
            "source_node_id": self.source_node_id or "",
        }


@dataclass
class ReactState:
    """React 세션 상태 (레거시 호환용)"""
    phase: ReactPhase = ReactPhase.IDLE
    db_suspect_count: int = 0
    processed_count: int = 0
    identified_relations: List[TableRelation] = field(default_factory=list)
    generated_cyphers: List[str] = field(default_factory=list)
    executed_count: int = 0
    errors: List[str] = field(default_factory=list)
    logs: List[str] = field(default_factory=list)
    
    def reset(self) -> None:
        """상태 초기화"""
        self.phase = ReactPhase.IDLE
        self.db_suspect_count = 0
        self.processed_count = 0
        self.identified_relations.clear()
        self.generated_cyphers.clear()
        self.executed_count = 0
        self.errors.clear()
        self.logs.clear()
    
    def add_relation(self, relation: TableRelation) -> None:
        """테이블 관계 추가"""
        self.identified_relations.append(relation)
    
    def add_cypher(self, cypher: str) -> None:
        """Cypher 쿼리 추가"""
        self.generated_cyphers.append(cypher)
    
    def add_error(self, error: str) -> None:
        """오류 추가"""
        self.errors.append(error)
        self.phase = ReactPhase.ERROR
    
    def log(self, message: str) -> None:
        """로그 추가"""
        self.logs.append(message)
    
    def get_progress(self) -> float:
        """진행률 (0.0 ~ 1.0)"""
        if self.db_suspect_count == 0:
            return 0.0
        return self.processed_count / self.db_suspect_count
    
    def to_dict(self) -> Dict[str, Any]:
        """딕셔너리로 변환"""
        return {
            "phase": self.phase.value,
            "db_suspect_count": self.db_suspect_count,
            "processed_count": self.processed_count,
            "identified_relations": len(self.identified_relations),
            "generated_cyphers": len(self.generated_cyphers),
            "executed_count": self.executed_count,
            "errors": self.errors,
            "progress": self.get_progress(),
        }


# 전역 상태 인스턴스
react_state = ReactState()
