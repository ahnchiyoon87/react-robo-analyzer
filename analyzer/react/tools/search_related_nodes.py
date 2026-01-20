"""관련 노드 검색 도구

Cypher 쿼리로 테이블과 관련된 노드들을 찾습니다.
"""

from typing import Any, Dict, List, Optional
from analyzer.react.tools.context import ToolContext


async def execute(
    context: ToolContext,
    table: str,
    schema: Optional[str] = None,
    relationship_type: Optional[str] = None,
) -> str:
    """
    Cypher 쿼리로 테이블과 관련된 노드들을 찾습니다.
    
    Args:
        context: ToolContext
        table: 테이블명
        schema: 스키마명 (선택)
        relationship_type: 관계 유형 (READS_FROM, WRITES_TO, REFERENCES)
    
    Returns:
        XML 형식의 결과
    """
    result_parts: List[str] = ["<tool_result>"]
    
    # 테이블 노드 찾기
    table_match = ""
    params: Dict[str, Any] = {"table": table}
    if schema:
        table_match = "MATCH (t:Table {name: $table, schema: $schema})"
        params["schema"] = schema
    else:
        table_match = "MATCH (t:Table {name: $table})"
    
    # 관계 타입 필터
    rel_filter = ""
    if relationship_type:
        rel_filter = f":{relationship_type}"
    
    query = f"""
    {table_match}
    OPTIONAL MATCH (t)<-[r{rel_filter}]-(src)
    WHERE src.file_name IS NOT NULL 
       OR src.procedure_name IS NOT NULL
       OR src.class_name IS NOT NULL
    WITH src, r, t
    ORDER BY src.file_name, src.procedure_name, src.class_name
    RETURN DISTINCT
        COALESCE(src.file_name, src.procedure_name, src.class_name) AS source_name,
        type(r) AS relation_type,
        t.name AS table_name,
        t.schema AS table_schema,
        labels(src) AS source_labels
    LIMIT 50
    """
    
    try:
        results = await context.neo4j_client.execute_with_params(query, params)
        
        if not results:
            result_parts.append("<message>No related nodes found</message>")
        else:
            result_parts.append("<related_nodes>")
            for record in results:
                result_parts.append("<node>")
                result_parts.append(f"<source_name>{record.get('source_name', '')}</source_name>")
                result_parts.append(f"<relation_type>{record.get('relation_type', '')}</relation_type>")
                result_parts.append(f"<table_name>{record.get('table_name', '')}</table_name>")
                if record.get('table_schema'):
                    result_parts.append(f"<table_schema>{record.get('table_schema')}</table_schema>")
                result_parts.append(f"<source_labels>{', '.join(record.get('source_labels', []))}</source_labels>")
                result_parts.append("</node>")
            result_parts.append("</related_nodes>")
    
    except Exception as e:
        result_parts.append(f"<error>{str(e)}</error>")
    
    result_parts.append("</tool_result>")
    return "\n".join(result_parts)

