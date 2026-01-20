"""리니지 서비스

데이터 리니지 관련 비즈니스 로직.
"""

import logging
from typing import Optional, Dict, Any, List

from clients.neo4j_client import Neo4jClient
from util.utility_tool import log_process


logger = logging.getLogger(__name__)


class LineageService:
    """리니지 서비스
    
    데이터 리니지 관련 비즈니스 로직을 담당합니다.
    """
    
    def __init__(self, client: Neo4jClient):
        self.client = client
    
    async def get_table_lineage(
        self,
        table_name: str,
        direction: str = "both",
        depth: int = 3,
    ) -> Dict[str, Any]:
        """테이블 리니지 조회
        
        Args:
            table_name: 테이블명
            direction: 방향 (upstream, downstream, both)
            depth: 탐색 깊이
            
        Returns:
            리니지 정보 (nodes, edges)
        """
        nodes = []
        edges = []
        
        # 기본 테이블 노드 조회
        base_query = """
            MATCH (t:Table)
            WHERE toLower(t.name) = toLower($table_name)
            RETURN 
                elementId(t) AS id,
                t.name AS name,
                t.schema AS schema,
                t.description AS description,
                'table' AS type
        """
        
        try:
            base_results = await self.client.execute_with_params(
                base_query, {"table_name": table_name}
            )
            
            if not base_results:
                return {"nodes": [], "edges": [], "error": "Table not found"}
            
            for r in base_results:
                nodes.append({
                    "id": r["id"],
                    "name": r["name"],
                    "schema": r["schema"],
                    "description": r["description"],
                    "type": "table",
                    "isRoot": True,
                })
            
            # Upstream (데이터 소스) 조회
            if direction in ("upstream", "both"):
                upstream_query = f"""
                    MATCH (t:Table)-[r:FK_TO_TABLE|READS_FROM|WRITES_TO*1..{depth}]-(related)
                    WHERE toLower(t.name) = toLower($table_name)
                    RETURN DISTINCT
                        elementId(related) AS id,
                        labels(related)[0] AS type,
                        coalesce(related.name, related.procedure_name, related.class_name) AS name,
                        related.schema AS schema,
                        related.description AS description
                """
                
                upstream_results = await self.client.execute_with_params(
                    upstream_query, {"table_name": table_name}
                )
                
                for r in upstream_results or []:
                    if r["id"] not in [n["id"] for n in nodes]:
                        nodes.append({
                            "id": r["id"],
                            "name": r["name"],
                            "schema": r["schema"],
                            "description": r["description"],
                            "type": r["type"].lower(),
                        })
            
            # 관계 조회
            edge_query = f"""
                MATCH (t:Table)-[r]-(related)
                WHERE toLower(t.name) = toLower($table_name)
                  AND type(r) IN ['FK_TO_TABLE', 'READS_FROM', 'WRITES_TO', 'FROM', 'WRITES']
                RETURN 
                    elementId(startNode(r)) AS source,
                    elementId(endNode(r)) AS target,
                    type(r) AS relation_type
            """
            
            edge_results = await self.client.execute_with_params(
                edge_query, {"table_name": table_name}
            )
            
            for r in edge_results or []:
                edges.append({
                    "source": r["source"],
                    "target": r["target"],
                    "type": r["relation_type"],
                })
            
            return {"nodes": nodes, "edges": edges}
            
        except Exception as e:
            logger.error(f"리니지 조회 실패: {e}")
            raise
    
    async def get_procedure_lineage(
        self,
        procedure_name: str,
        depth: int = 2,
    ) -> Dict[str, Any]:
        """프로시저 리니지 조회
        
        Args:
            procedure_name: 프로시저/함수명
            depth: 탐색 깊이
            
        Returns:
            리니지 정보 (nodes, edges)
        """
        nodes = []
        edges = []
        
        # 프로시저 및 관련 테이블 조회
        query = f"""
            MATCH (p)
            WHERE (p:PROCEDURE OR p:FUNCTION)
              AND toLower(p.procedure_name) = toLower($proc_name)
            OPTIONAL MATCH (p)-[r:FROM|WRITES|CALLS]->(related)
            RETURN 
                elementId(p) AS proc_id,
                p.procedure_name AS proc_name,
                p.summary AS proc_summary,
                collect(DISTINCT {{
                    id: elementId(related),
                    name: coalesce(related.name, related.procedure_name),
                    type: labels(related)[0],
                    relation: type(r)
                }}) AS related_nodes
        """
        
        try:
            results = await self.client.execute_with_params(
                query, {"proc_name": procedure_name}
            )
            
            if not results:
                return {"nodes": [], "edges": [], "error": "Procedure not found"}
            
            for r in results:
                # 프로시저 노드
                nodes.append({
                    "id": r["proc_id"],
                    "name": r["proc_name"],
                    "summary": r["proc_summary"],
                    "type": "procedure",
                    "isRoot": True,
                })
                
                # 관련 노드
                for related in r["related_nodes"]:
                    if related.get("id"):
                        nodes.append({
                            "id": related["id"],
                            "name": related["name"],
                            "type": related["type"].lower() if related["type"] else "unknown",
                        })
                        edges.append({
                            "source": r["proc_id"],
                            "target": related["id"],
                            "type": related["relation"],
                        })
            
            return {"nodes": nodes, "edges": edges}
            
        except Exception as e:
            logger.error(f"프로시저 리니지 조회 실패: {e}")
            raise
    
    async def get_etl_patterns(
        self,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """ETL 패턴 조회
        
        Args:
            limit: 결과 제한
            
        Returns:
            ETL 패턴 목록
        """
        query = f"""
            MATCH (source:Table)<-[:FROM]-(stmt)-[:WRITES]->(target:Table)
            WHERE source <> target
            RETURN 
                source.name AS source_table,
                source.schema AS source_schema,
                labels(stmt)[0] AS operation,
                target.name AS target_table,
                target.schema AS target_schema,
                count(*) AS occurrence
            ORDER BY occurrence DESC
            LIMIT {limit}
        """
        
        try:
            results = await self.client.execute_queries([query])
            return results[0] if results and results[0] else []
        except Exception as e:
            logger.error(f"ETL 패턴 조회 실패: {e}")
            raise

