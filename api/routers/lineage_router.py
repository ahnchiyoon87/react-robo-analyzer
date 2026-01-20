"""데이터 리니지 API 라우터

데이터 리니지 그래프 조회 및 분석 관련 API 엔드포인트.
"""

import logging
from typing import List

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from clients.neo4j_client import Neo4jClient
from analyzer.lineage_analyzer import analyze_lineage_from_sql
from config.settings import settings
from util.stream_utils import build_error_body


router = APIRouter(prefix=settings.api_prefix, tags=["lineage"])
logger = logging.getLogger(__name__)


# =============================================================================
# 요청/응답 모델
# =============================================================================

class LineageAnalyzeRequest(BaseModel):
    """데이터 리니지 분석 요청"""
    sqlContent: str
    fileName: str = ""
    dbms: str = "oracle"


class LineageNode(BaseModel):
    """리니지 노드"""
    id: str
    name: str
    type: str  # SOURCE, TARGET, ETL
    properties: dict = {}


class LineageEdge(BaseModel):
    """리니지 엣지"""
    id: str
    source: str
    target: str
    type: str  # DATA_FLOW_TO, TRANSFORMS_TO
    properties: dict = {}


class LineageGraphResponse(BaseModel):
    """데이터 리니지 그래프 응답"""
    nodes: List[LineageNode]
    edges: List[LineageEdge]
    stats: dict = {}


# =============================================================================
# 데이터 리니지 API
# =============================================================================

@router.get("/lineage/")
async def get_lineage_graph():
    """데이터 리니지 그래프 조회
    
    Response: JSON
        nodes: [{ id, name, type, properties }, ...]
        edges: [{ id, source, target, type, properties }, ...]
        stats: { etlCount, sourceCount, targetCount, flowCount }
    """
    logger.info("[API] 리니지 조회 요청")
    
    client = Neo4jClient()
    try:
        # DataSource, ETLProcess 노드 조회
        node_query = """
            MATCH (__cy_n__)
            WHERE (__cy_n__:DataSource OR __cy_n__:ETLProcess)
            RETURN __cy_n__.name AS name,
                   labels(__cy_n__)[0] AS nodeType,
                   elementId(__cy_n__) AS id,
                   properties(__cy_n__) AS properties
            ORDER BY nodeType, name
        """
        
        # 관계 조회 쿼리
        rel_query = """
            MATCH (__cy_src__)-[__cy_r__]->(__cy_tgt__)
            WHERE (__cy_src__:DataSource OR __cy_src__:ETLProcess)
              AND (__cy_tgt__:DataSource OR __cy_tgt__:ETLProcess)
              AND type(__cy_r__) IN ['DATA_FLOW_TO', 'TRANSFORMS_TO']
            RETURN elementId(__cy_r__) AS id,
                   elementId(__cy_src__) AS source,
                   elementId(__cy_tgt__) AS target,
                   type(__cy_r__) AS relType,
                   properties(__cy_r__) AS properties
        """
        
        # 통계 쿼리
        stats_query = """
            MATCH (__cy_n__)
            WHERE (__cy_n__:DataSource OR __cy_n__:ETLProcess)
            WITH 
                sum(CASE WHEN __cy_n__:ETLProcess THEN 1 ELSE 0 END) AS etlCount,
                sum(CASE WHEN __cy_n__:DataSource AND __cy_n__.type = 'SOURCE' THEN 1 ELSE 0 END) AS sourceCount,
                sum(CASE WHEN __cy_n__:DataSource AND __cy_n__.type = 'TARGET' THEN 1 ELSE 0 END) AS targetCount
            RETURN etlCount, sourceCount, targetCount
        """
        
        # 쿼리 실행
        node_result, rel_result, stats_result = await client.execute_queries([
            node_query, rel_query, stats_query
        ])
        
        # 응답 변환
        nodes = []
        for record in node_result:
            node_type = record.get("nodeType", "Unknown")
            if node_type == "DataSource":
                node_type = record.get("properties", {}).get("type", "SOURCE")
            elif node_type == "ETLProcess":
                node_type = "ETL"
            
            nodes.append({
                "id": record["id"],
                "name": record["name"],
                "type": node_type,
                "properties": record.get("properties", {})
            })
        
        edges = []
        for record in rel_result:
            edges.append({
                "id": record["id"],
                "source": record["source"],
                "target": record["target"],
                "type": record["relType"],
                "properties": record.get("properties", {})
            })
        
        stats = {}
        if stats_result:
            stats = {
                "etlCount": stats_result[0].get("etlCount", 0),
                "sourceCount": stats_result[0].get("sourceCount", 0),
                "targetCount": stats_result[0].get("targetCount", 0),
                "flowCount": len(edges)
            }
        
        logger.info(
            "[API] 리니지 조회 완료 | nodes=%d | edges=%d",
            len(nodes), len(edges)
        )
        
        return {
            "nodes": nodes,
            "edges": edges,
            "stats": stats
        }
    
    except Exception as e:
        logger.error("[API] 리니지 조회 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.post("/lineage/analyze/")
async def analyze_lineage(request: Request, body: LineageAnalyzeRequest):
    """ETL 코드에서 데이터 리니지 추출 및 Neo4j 저장
    
    Request Body:
        sqlContent: SQL 소스 코드 (필수)
        fileName: 파일명 (선택)
        dbms: DBMS 타입 (기본: oracle)
    
    Response: JSON
        lineages: [{ etl_name, source_tables, target_tables, operation_type }, ...]
        stats: { etl_nodes, data_sources, data_flows }
    """
    logger.info("[API] 리니지 분석 요청 | file=%s", body.fileName)
    
    try:
        lineage_list, stats = await analyze_lineage_from_sql(
            sql_content=body.sqlContent,
            file_name=body.fileName,
            dbms=body.dbms,
        )
        
        # 응답 변환
        lineages = [
            {
                "etl_name": l.etl_name,
                "source_tables": l.source_tables,
                "target_tables": l.target_tables,
                "operation_type": l.operation_type,
            }
            for l in lineage_list
        ]
        
        logger.info(
            "[API] 리니지 분석 완료 | lineages=%d | etl=%d | sources=%d | flows=%d",
            len(lineages),
            stats.get("etl_nodes", 0),
            stats.get("data_sources", 0),
            stats.get("data_flows", 0),
        )
        
        return {
            "lineages": lineages,
            "stats": stats
        }
    
    except Exception as e:
        logger.error("[API] 리니지 분석 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
