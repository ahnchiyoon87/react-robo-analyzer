"""그래프 API 라우터

Neo4j 그래프 데이터 조회 관련 API 엔드포인트.
"""

import logging

from fastapi import APIRouter, HTTPException, Request

from clients.neo4j_client import Neo4jClient
from config.settings import settings
from util.stream_utils import build_error_body


router = APIRouter(prefix=settings.api_prefix, tags=["graph"])
logger = logging.getLogger(__name__)


@router.get("/graph/")
async def get_graph_data(request: Request):
    """Neo4j에서 기존 그래프 데이터 조회
    
    Response: JSON
        Nodes: [{ "Node ID", "Labels", "Properties" }, ...]
        Relationships: [{ "Relationship ID", "Start Node ID", "End Node ID", "Type", "Properties" }, ...]
    """
    logger.info("[API] 그래프 데이터 조회")

    client = Neo4jClient()
    try:
        # 노드 조회 (전체 노드)
        node_query = """
            MATCH (__cy_n__)
            RETURN elementId(__cy_n__) AS nodeId, labels(__cy_n__) AS labels, properties(__cy_n__) AS props
        """
        
        # 관계 조회 (전체 관계)
        rel_query = """
            MATCH (__cy_a__)-[__cy_r__]->(__cy_b__)
            RETURN elementId(__cy_r__) AS relId, 
                   elementId(__cy_a__) AS startId, 
                   elementId(__cy_b__) AS endId, 
                   type(__cy_r__) AS relType, 
                   properties(__cy_r__) AS props
        """
        
        results = await client.execute_queries([node_query, rel_query])
        node_result = results[0] if results else []
        rel_result = results[1] if len(results) > 1 else []
        
        # 응답 형식 변환 (분석 API와 동일한 형식)
        nodes = []
        for record in node_result:
            nodes.append({
                "Node ID": record["nodeId"],
                "Labels": record["labels"],
                "Properties": record["props"]
            })
        
        relationships = []
        for record in rel_result:
            relationships.append({
                "Relationship ID": record["relId"],
                "Start Node ID": record["startId"],
                "End Node ID": record["endId"],
                "Type": record["relType"],
                "Properties": record["props"]
            })
        
        logger.info(
            "[API] 그래프 데이터 조회 완료 | nodes=%d | relationships=%d",
            len(nodes), len(relationships)
        )
        
        return {
            "Nodes": nodes,
            "Relationships": relationships
        }
    except Exception as e:
        logger.error("[API] 그래프 조회 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.get("/graph/related-tables/{table_name}")
async def get_related_tables(table_name: str, request: Request):
    """특정 테이블과 연결된 모든 테이블 조회 (FK_TO_TABLE 관계 포함)
    
    Path Params:
        table_name: 기준 테이블명
    
    Response: JSON
        tables: [{ name, schema, description }, ...]
        relationships: [{ from_table, to_table, type, column_pairs: [{source, target}] }, ...]
    """
    logger.info("[API] 관련 테이블 조회 요청 | table=%s", table_name)
    
    client = Neo4jClient()
    try:
        safe_table_name = table_name.replace("'", "\\'").replace('"', '\\"')
        
        # 1. FK_TO_TABLE 관계 조회 (sourceColumn, targetColumn, source 포함)
        fk_query = f"""
            MATCH (__cy_t1__:Table)-[__cy_r__:FK_TO_TABLE]->(__cy_t2__:Table)
            WHERE __cy_t1__.name = '{safe_table_name}' OR __cy_t2__.name = '{safe_table_name}'
               OR __cy_t1__.fqn ENDS WITH '{safe_table_name}' OR __cy_t2__.fqn ENDS WITH '{safe_table_name}'
            RETURN __cy_t1__.name AS from_table, 
                   __cy_t1__.schema_name AS from_schema,
                   __cy_t1__.description AS from_desc,
                   __cy_t2__.name AS to_table, 
                   __cy_t2__.schema_name AS to_schema,
                   __cy_t2__.description AS to_desc,
                   __cy_r__.sourceColumn AS source_column,
                   __cy_r__.targetColumn AS target_column,
                   COALESCE(__cy_r__.source, 'ddl') AS source,
                   type(__cy_r__) AS rel_type
        """
        
        # 2. 같은 프로시저에서 참조되는 테이블 (CO_REFERENCED)
        proc_query = f"""
            MATCH (__cy_t__:Table)
            WHERE __cy_t__.name = '{safe_table_name}' OR __cy_t__.fqn ENDS WITH '{safe_table_name}'
            
            OPTIONAL MATCH (__cy_t__)<-[:FROM|WRITES]-(__cy_s1__)<-[:PARENT_OF*]-(__cy_proc__)
            OPTIONAL MATCH (__cy_proc__)-[:PARENT_OF*]->(__cy_s2__)-[:FROM|WRITES]->(__cy_t2__:Table)
            WHERE __cy_t2__ <> __cy_t__
            
            WITH __cy_t__, COLLECT(DISTINCT {{
                name: __cy_t2__.name, 
                schema: __cy_t2__.schema_name, 
                description: __cy_t2__.description
            }}) AS proc_related
            
            RETURN __cy_t__.name AS base_table, 
                   __cy_t__.schema_name AS base_schema,
                   proc_related
        """
        
        fk_results = await client.execute_queries([fk_query])
        proc_results = await client.execute_queries([proc_query])
        
        fk_result = fk_results[0] if fk_results else []
        proc_result = proc_results[0] if proc_results else []
        
        tables = []
        relationships = []
        seen_tables = set()
        seen_rels = set()
        
        # 기준 테이블 추가
        seen_tables.add(table_name)
        
        # FK_TO_TABLE 관계 처리
        fk_by_table_pair = {}  # (from_table, to_table) -> { source, column_pairs }
        
        for record in fk_result:
            from_table = record.get("from_table")
            to_table = record.get("to_table")
            source_column = record.get("source_column") or ""
            target_column = record.get("target_column") or ""
            source_type = record.get("source") or "ddl"
            
            # 테이블 추가
            if from_table and from_table not in seen_tables:
                seen_tables.add(from_table)
                tables.append({
                    "name": from_table,
                    "schema": record.get("from_schema") or "public",
                    "description": record.get("from_desc")
                })
            
            if to_table and to_table not in seen_tables:
                seen_tables.add(to_table)
                tables.append({
                    "name": to_table,
                    "schema": record.get("to_schema") or "public",
                    "description": record.get("to_desc")
                })
            
            # 테이블 페어별로 column_pairs 그룹화
            pair_key = (from_table, to_table)
            if pair_key not in fk_by_table_pair:
                fk_by_table_pair[pair_key] = {
                    "source": source_type,
                    "column_pairs": []
                }
            
            # 컬럼 페어 추가
            if source_column or target_column:
                fk_by_table_pair[pair_key]["column_pairs"].append({
                    "source": source_column,
                    "target": target_column
                })
        
        # 관계 리스트로 변환
        for (from_table, to_table), data in fk_by_table_pair.items():
            rel_key = f"{from_table}->{to_table}"
            if rel_key not in seen_rels:
                seen_rels.add(rel_key)
                relationships.append({
                    "from_table": from_table,
                    "to_table": to_table,
                    "type": "FK_TO_TABLE",
                    "source": data["source"],
                    "column_pairs": data["column_pairs"]
                })
        
        # CO_REFERENCED 관계 처리
        for record in proc_result:
            base_table = record.get("base_table")
            for item in record.get("proc_related", []):
                if item.get("name") and item["name"] not in seen_tables:
                    seen_tables.add(item["name"])
                    tables.append({
                        "name": item["name"],
                        "schema": item.get("schema") or "public",
                        "description": item.get("description")
                    })
                    
                    rel_key = f"{base_table}->{item['name']}"
                    if rel_key not in seen_rels:
                        seen_rels.add(rel_key)
                        relationships.append({
                            "from_table": base_table,
                            "to_table": item["name"],
                            "type": "CO_REFERENCED",
                            "source": "procedure",
                            "column_pairs": []
                        })
        
        logger.info("[API] 관련 테이블 조회 완료 | table=%s | tables=%d | rels=%d", 
                    table_name, len(tables), len(relationships))
        
        return {
            "base_table": table_name,
            "tables": tables,
            "relationships": relationships
        }
    except Exception as e:
        logger.error("[API] 관련 테이블 조회 실패 | table=%s | error=%s", table_name, e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()

