"""Cypher 쿼리 생성 도구

테이블 관계를 Cypher MERGE 쿼리로 생성합니다.
"""

from typing import Any, Dict, List
from analyzer.react.tools.context import ToolContext


async def execute(
    context: ToolContext,
    relationships: List[Dict[str, Any]],
) -> str:
    """
    테이블 관계를 Cypher MERGE 쿼리로 생성합니다.
    
    Args:
        context: ToolContext
        relationships: 관계 정보 리스트
    
    Returns:
        생성된 Cypher 쿼리
    """
    result_parts: List[str] = ["<tool_result>"]
    result_parts.append("<cypher_queries>")
    
    # 관계 유형별로 그룹화
    reads_from = [r for r in relationships if r.get("relation_type") == "READS_FROM"]
    writes_to = [r for r in relationships if r.get("relation_type") == "WRITES_TO"]
    references = [r for r in relationships if r.get("relation_type") == "REFERENCES"]
    
    # WRITES_TO 관계 쿼리 생성
    if writes_to:
        query = """
        UNWIND $items AS item
        
        MERGE (t:Table {name: item.target, schema: item.schema})
        ON CREATE SET 
            t.description = '',
            t.description_source = '',
            t.table_type = 'BASE TABLE',
            t.db = 'unknown'
        
        WITH t, item
        OPTIONAL MATCH (src)
        WHERE src.file_name = item.source
           OR src.procedure_name = item.source
           OR src.class_name = item.source
        
        WITH t, src, item
        WHERE src IS NOT NULL
        MERGE (src)-[r:WRITES_TO]->(t)
        SET r.confidence = item.confidence,
            r.source = 'react'
        
        RETURN count(r) AS created
        """
        
        items = []
        for rel in writes_to:
            items.append({
                "source": rel.get("source", ""),
                "target": rel.get("target", ""),
                "schema": rel.get("target_schema", "public"),
                "confidence": rel.get("confidence", 0.7),
            })
        
        result_parts.append("<query type='WRITES_TO'>")
        result_parts.append(f"<cypher><![CDATA[{query}]]></cypher>")
        result_parts.append(f"<items>{len(items)}</items>")
        result_parts.append("</query>")
    
    # READS_FROM 관계 쿼리 생성
    if reads_from:
        query = """
        UNWIND $items AS item
        
        MERGE (t:Table {name: item.target, schema: item.schema})
        ON CREATE SET 
            t.description = '',
            t.description_source = '',
            t.table_type = 'BASE TABLE',
            t.db = 'unknown'
        
        WITH t, item
        OPTIONAL MATCH (src)
        WHERE src.file_name = item.source
           OR src.procedure_name = item.source
           OR src.class_name = item.source
        
        WITH t, src, item
        WHERE src IS NOT NULL
        MERGE (src)-[r:READS_FROM]->(t)
        SET r.confidence = item.confidence,
            r.source = 'react'
        
        RETURN count(r) AS created
        """
        
        items = []
        for rel in reads_from:
            items.append({
                "source": rel.get("source", ""),
                "target": rel.get("target", ""),
                "schema": rel.get("target_schema", "public"),
                "confidence": rel.get("confidence", 0.7),
            })
        
        result_parts.append("<query type='READS_FROM'>")
        result_parts.append(f"<cypher><![CDATA[{query}]]></cypher>")
        result_parts.append(f"<items>{len(items)}</items>")
        result_parts.append("</query>")
    
    # REFERENCES 관계 쿼리 생성
    if references:
        query = """
        UNWIND $items AS item
        
        MERGE (t:Table {name: item.target, schema: item.schema})
        ON CREATE SET 
            t.description = '',
            t.description_source = '',
            t.table_type = 'BASE TABLE',
            t.db = 'unknown'
        
        WITH t, item
        OPTIONAL MATCH (src)
        WHERE src.file_name = item.source
           OR src.procedure_name = item.source
           OR src.class_name = item.source
        
        WITH t, src, item
        WHERE src IS NOT NULL
        MERGE (src)-[r:REFERENCES]->(t)
        SET r.confidence = item.confidence,
            r.source = 'react'
        
        RETURN count(r) AS created
        """
        
        items = []
        for rel in references:
            items.append({
                "source": rel.get("source", ""),
                "target": rel.get("target", ""),
                "schema": rel.get("target_schema", "public"),
                "confidence": rel.get("confidence", 0.7),
            })
        
        result_parts.append("<query type='REFERENCES'>")
        result_parts.append(f"<cypher><![CDATA[{query}]]></cypher>")
        result_parts.append(f"<items>{len(items)}</items>")
        result_parts.append("</query>")
    
    result_parts.append("</cypher_queries>")
    result_parts.append("</tool_result>")
    return "\n".join(result_parts)

