"""React Agent 검색 도구

벡터 검색 및 스키마 조회 기능 제공.
"""

from typing import List, Dict, Any, Optional
from clients.neo4j_client import Neo4jClient


async def search_tables(
    client: Neo4jClient,
    query_vector: List[float],
    limit: int = 5,
    min_score: float = 0.5,
) -> List[Dict[str, Any]]:
    """벡터 검색으로 관련 테이블 조회
    
    Args:
        client: Neo4j 클라이언트
        query_vector: 검색 벡터
        limit: 결과 제한
        min_score: 최소 유사도 점수
        
    Returns:
        [{name, schema, description, score}, ...]
    """
    query = f"""
        CALL db.index.vector.queryNodes('table_vector_index', {limit}, $vector)
        YIELD node, score
        WHERE score > {min_score}
        RETURN 
            node.name AS name,
            node.schema AS schema,
            node.description AS description,
            score
        ORDER BY score DESC
    """
    
    try:
        results = await client.execute_with_params(query, {"vector": query_vector})
        return [
            {
                "name": r["name"],
                "schema": r["schema"],
                "description": r["description"],
                "score": r["score"],
            }
            for r in results
        ]
    except Exception:
        # 벡터 인덱스가 없는 경우
        return []


async def search_columns(
    client: Neo4jClient,
    query_vector: List[float],
    table_name: Optional[str] = None,
    limit: int = 10,
    min_score: float = 0.5,
) -> List[Dict[str, Any]]:
    """벡터 검색으로 관련 컬럼 조회
    
    Args:
        client: Neo4j 클라이언트
        query_vector: 검색 벡터
        table_name: 특정 테이블 필터 (선택)
        limit: 결과 제한
        min_score: 최소 유사도 점수
        
    Returns:
        [{name, table_name, dtype, description, score}, ...]
    """
    table_filter = ""
    if table_name:
        table_filter = f"AND t.name = '{table_name}'"
    
    query = f"""
        CALL db.index.vector.queryNodes('column_vector_index', {limit}, $vector)
        YIELD node AS c, score
        WHERE score > {min_score}
        MATCH (t:Table)-[:HAS_COLUMN]->(c)
        {table_filter}
        RETURN 
            c.name AS name,
            t.name AS table_name,
            c.dtype AS dtype,
            c.description AS description,
            score
        ORDER BY score DESC
    """
    
    try:
        results = await client.execute_with_params(query, {"vector": query_vector})
        return [
            {
                "name": r["name"],
                "table_name": r["table_name"],
                "dtype": r["dtype"],
                "description": r["description"],
                "score": r["score"],
            }
            for r in results
        ]
    except Exception:
        # 벡터 인덱스가 없는 경우
        return []


async def get_table_schema(
    client: Neo4jClient,
    table_name: str,
    schema_name: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """테이블 스키마 조회
    
    Args:
        client: Neo4j 클라이언트
        table_name: 테이블명
        schema_name: 스키마명 (선택)
        
    Returns:
        {name, schema, description, columns: [{name, dtype, description, nullable}]}
    """
    schema_filter = ""
    params = {"table_name": table_name}
    
    if schema_name:
        schema_filter = "AND t.schema = $schema_name"
        params["schema_name"] = schema_name
    
    query = f"""
        MATCH (t:Table)
        WHERE t.name = $table_name {schema_filter}
        OPTIONAL MATCH (t)-[:HAS_COLUMN]->(c:Column)
        WITH t, collect({{
            name: c.name,
            dtype: c.dtype,
            description: c.description,
            nullable: c.nullable,
            pk_constraint: c.pk_constraint
        }}) AS columns
        RETURN 
            t.name AS name,
            t.schema AS schema,
            t.description AS description,
            t.table_type AS table_type,
            columns
        LIMIT 1
    """
    
    try:
        results = await client.execute_with_params(query, params)
        if results:
            r = results[0]
            return {
                "name": r["name"],
                "schema": r["schema"],
                "description": r["description"],
                "table_type": r["table_type"],
                "columns": [c for c in r["columns"] if c.get("name")],
            }
        return None
    except Exception:
        return None


async def search_tables_by_name(
    client: Neo4jClient,
    name_pattern: str,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """이름 패턴으로 테이블 검색
    
    Args:
        client: Neo4j 클라이언트
        name_pattern: 테이블명 패턴 (대소문자 무시)
        limit: 결과 제한
        
    Returns:
        [{name, schema, description}, ...]
    """
    query = f"""
        MATCH (t:Table)
        WHERE toLower(t.name) CONTAINS toLower($pattern)
        RETURN 
            t.name AS name,
            t.schema AS schema,
            t.description AS description
        ORDER BY t.name
        LIMIT {limit}
    """
    
    try:
        results = await client.execute_with_params(query, {"pattern": name_pattern})
        return [
            {
                "name": r["name"],
                "schema": r["schema"],
                "description": r["description"],
            }
            for r in results
        ]
    except Exception:
        return []

