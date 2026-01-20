"""스키마 서비스

데이터베이스 스키마 관련 비즈니스 로직.
"""

import logging
from typing import Optional, Dict, Any, List

from clients.neo4j_client import Neo4jClient
from util.utility_tool import log_process, escape_for_cypher


logger = logging.getLogger(__name__)


class SchemaService:
    """스키마 서비스
    
    테이블/컬럼 스키마 관련 비즈니스 로직을 담당합니다.
    """
    
    def __init__(self, client: Neo4jClient):
        self.client = client
    
    async def get_tables(
        self,
        schema: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """테이블 목록 조회
        
        Args:
            schema: 스키마 필터 (선택)
            search: 검색어 (선택)
            limit: 결과 제한
            
        Returns:
            테이블 목록
        """
        conditions = []
        params = {}
        
        if schema:
            conditions.append("t.schema = $schema")
            params["schema"] = schema
        
        if search:
            conditions.append("toLower(t.name) CONTAINS toLower($search)")
            params["search"] = search
        
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        
        query = f"""
            MATCH (t:Table)
            {where_clause}
            OPTIONAL MATCH (t)-[:HAS_COLUMN]->(c:Column)
            WITH t, count(c) AS column_count
            RETURN 
                t.name AS name,
                t.schema AS schema,
                t.db AS db,
                t.description AS description,
                t.table_type AS table_type,
                column_count
            ORDER BY t.schema, t.name
            LIMIT {limit}
        """
        
        try:
            results = await self.client.execute_with_params(query, params)
            return results or []
        except Exception as e:
            logger.error(f"테이블 조회 실패: {e}")
            raise
    
    async def get_table_detail(
        self,
        table_name: str,
        schema: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """테이블 상세 정보 조회
        
        Args:
            table_name: 테이블명
            schema: 스키마명 (선택)
            
        Returns:
            테이블 상세 정보
        """
        params = {"table_name": table_name}
        schema_filter = ""
        
        if schema:
            schema_filter = "AND t.schema = $schema"
            params["schema"] = schema
        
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
            OPTIONAL MATCH (t)-[fk:FK_TO_TABLE]->(ref:Table)
            WITH t, columns, collect({{
                target_table: ref.name,
                target_schema: ref.schema,
                source_column: fk.sourceColumn,
                target_column: fk.targetColumn
            }}) AS foreign_keys
            RETURN 
                t.name AS name,
                t.schema AS schema,
                t.db AS db,
                t.description AS description,
                t.analyzed_description AS analyzed_description,
                t.table_type AS table_type,
                columns,
                foreign_keys
            LIMIT 1
        """
        
        try:
            results = await self.client.execute_with_params(query, params)
            if results:
                return results[0]
            return None
        except Exception as e:
            logger.error(f"테이블 상세 조회 실패: {e}")
            raise
    
    async def get_columns(
        self,
        table_name: str,
        schema: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """테이블 컬럼 목록 조회
        
        Args:
            table_name: 테이블명
            schema: 스키마명 (선택)
            
        Returns:
            컬럼 목록
        """
        params = {"table_name": table_name}
        schema_filter = ""
        
        if schema:
            schema_filter = "AND t.schema = $schema"
            params["schema"] = schema
        
        query = f"""
            MATCH (t:Table)-[:HAS_COLUMN]->(c:Column)
            WHERE t.name = $table_name {schema_filter}
            RETURN 
                c.name AS name,
                c.dtype AS dtype,
                c.description AS description,
                c.analyzed_description AS analyzed_description,
                c.nullable AS nullable,
                c.pk_constraint AS pk_constraint,
                t.name AS table_name,
                t.schema AS table_schema
            ORDER BY c.name
        """
        
        try:
            results = await self.client.execute_with_params(query, params)
            return results or []
        except Exception as e:
            logger.error(f"컬럼 조회 실패: {e}")
            raise
    
    async def search_schema(
        self,
        query_text: str,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """스키마 검색 (테이블 + 컬럼)
        
        Args:
            query_text: 검색어
            limit: 결과 제한
            
        Returns:
            검색 결과 (tables, columns)
        """
        params = {"search": query_text}
        
        # 테이블 검색
        table_query = f"""
            MATCH (t:Table)
            WHERE toLower(t.name) CONTAINS toLower($search)
               OR toLower(t.description) CONTAINS toLower($search)
            RETURN 
                t.name AS name,
                t.schema AS schema,
                t.description AS description,
                'table' AS type
            ORDER BY t.name
            LIMIT {limit}
        """
        
        # 컬럼 검색
        column_query = f"""
            MATCH (t:Table)-[:HAS_COLUMN]->(c:Column)
            WHERE toLower(c.name) CONTAINS toLower($search)
               OR toLower(c.description) CONTAINS toLower($search)
            RETURN 
                c.name AS name,
                t.name AS table_name,
                t.schema AS schema,
                c.dtype AS dtype,
                c.description AS description,
                'column' AS type
            ORDER BY t.name, c.name
            LIMIT {limit}
        """
        
        try:
            table_results = await self.client.execute_with_params(table_query, params)
            column_results = await self.client.execute_with_params(column_query, params)
            
            return {
                "tables": table_results or [],
                "columns": column_results or [],
            }
        except Exception as e:
            logger.error(f"스키마 검색 실패: {e}")
            raise
    
    async def update_table_description(
        self,
        table_name: str,
        description: str,
        schema: Optional[str] = None,
    ) -> bool:
        """테이블 설명 업데이트
        
        Args:
            table_name: 테이블명
            description: 새 설명
            schema: 스키마명 (선택)
            
        Returns:
            업데이트 성공 여부
        """
        params = {
            "table_name": table_name,
            "description": escape_for_cypher(description),
        }
        schema_filter = ""
        
        if schema:
            schema_filter = "AND t.schema = $schema"
            params["schema"] = schema
        
        query = f"""
            MATCH (t:Table)
            WHERE t.name = $table_name {schema_filter}
            SET t.description = $description,
                t.description_source = 'manual'
            RETURN t.name AS name
        """
        
        try:
            results = await self.client.execute_with_params(query, params)
            return bool(results)
        except Exception as e:
            logger.error(f"테이블 설명 업데이트 실패: {e}")
            raise

