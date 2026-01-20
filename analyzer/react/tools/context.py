"""Tool Context

도구 실행에 필요한 컨텍스트를 제공합니다.
"""

from dataclasses import dataclass
from typing import Optional, List

from clients.neo4j_client import Neo4jClient
from store.db_suspect_store import DbSuspectNode


@dataclass(slots=True)
class ToolContext:
    """
    공용 툴 실행 컨텍스트.
    
    Neo4j 클라이언트와 DB 의심노드를 전달합니다.
    """
    neo4j_client: Neo4jClient
    db_suspect_node: DbSuspectNode
    
    # ReAct 요청 단위 상관관계용
    react_run_id: Optional[str] = None
    
    # 도구 파라미터 제한
    table_top_k: int = 20
    table_relation_limit: int = 20
    column_relation_limit: int = 10
    search_table_keyword_limit: int = 10
    get_table_schema_table_name_limit: int = 10
    
    # 스키마 필터
    schema_filter: Optional[List[str]] = None
    
    tool_power_level: float = 1.0
    
    def scaled(self, value: int) -> int:
        """TOOL_POWER_LEVEL을 적용한 정수 값을 반환"""
        scaled = int(value * self.tool_power_level)
        return scaled if scaled > 0 else 1
    
    def with_overrides(
        self,
        *,
        table_top_k: Optional[int] = None,
        table_relation_limit: Optional[int] = None,
        column_relation_limit: Optional[int] = None,
        search_table_keyword_limit: Optional[int] = None,
        get_table_schema_table_name_limit: Optional[int] = None,
        schema_filter: Optional[List[str]] = None,
    ) -> "ToolContext":
        """필요시 일부 파라미터를 오버라이드한 새로운 컨텍스트 생성"""
        return ToolContext(
            neo4j_client=self.neo4j_client,
            db_suspect_node=self.db_suspect_node,
            react_run_id=self.react_run_id,
            table_top_k=table_top_k or self.table_top_k,
            table_relation_limit=table_relation_limit or self.table_relation_limit,
            column_relation_limit=column_relation_limit or self.column_relation_limit,
            search_table_keyword_limit=search_table_keyword_limit or self.search_table_keyword_limit,
            get_table_schema_table_name_limit=get_table_schema_table_name_limit or self.get_table_schema_table_name_limit,
            schema_filter=schema_filter if schema_filter is not None else self.schema_filter,
            tool_power_level=self.tool_power_level,
        )

