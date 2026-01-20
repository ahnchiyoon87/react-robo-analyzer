"""DW Star Schema API 라우터

OLAP 스타스키마 등록 및 벡터라이징 관련 API 엔드포인트.
"""

import logging
from typing import Optional, List

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from clients.neo4j_client import Neo4jClient
from config.settings import settings
from util.stream_utils import build_error_body
from util.utility_tool import escape_for_cypher


router = APIRouter(prefix=settings.api_prefix, tags=["dw"])
logger = logging.getLogger(__name__)


# =============================================================================
# 요청/응답 모델
# =============================================================================

class DWColumnInfo(BaseModel):
    """DW 컬럼 정보"""
    name: str
    dtype: str = "VARCHAR"
    description: Optional[str] = None
    is_pk: bool = False
    is_fk: bool = False
    fk_target_table: Optional[str] = None


class DWDimensionInfo(BaseModel):
    """DW 디멘전 테이블 정보"""
    name: str
    columns: List[DWColumnInfo] = []
    source_tables: List[str] = []


class DWFactTableInfo(BaseModel):
    """DW 팩트 테이블 정보"""
    name: str
    columns: List[DWColumnInfo] = []
    source_tables: List[str] = []


class DWStarSchemaRequest(BaseModel):
    """DW 스타스키마 등록 요청"""
    cube_name: str
    db_name: str = "postgres"
    dw_schema: str = "dw"
    fact_table: DWFactTableInfo
    dimensions: List[DWDimensionInfo] = []
    create_embeddings: bool = True


# =============================================================================
# DW Star Schema API
# =============================================================================

@router.post("/schema/dw-tables")
async def register_dw_star_schema(
    request: Request,
    body: DWStarSchemaRequest
):
    """DW 스타스키마 테이블/컬럼을 Neo4j에 등록하고 벡터 임베딩 생성"""
    from openai import AsyncOpenAI
    from clients.embedding_client import EmbeddingClient
    
    api_key = request.headers.get("X-API-Key") or settings.llm.api_key
    
    logger.info("[API] DW 스타스키마 등록 시작 | cube=%s | schema=%s", body.cube_name, body.dw_schema)
    
    client = Neo4jClient()
    tables_created = 0
    columns_created = 0
    embeddings_created = 0
    
    try:
        queries = []
        
        # 1. Schema 노드 생성/업데이트
        queries.append(f"""
            MERGE (__cy_s__:Schema {{db: '{escape_for_cypher(body.db_name)}', name: '{escape_for_cypher(body.dw_schema)}'}})
            SET __cy_s__.description = 'Data Warehouse schema for OLAP cubes',
                __cy_s__.type = 'DW',
                __cy_s__.updated_at = datetime()
            RETURN __cy_s__
        """)
        
        # 2. 디멘전 테이블 생성
        for dim in body.dimensions:
            dim_table = dim.name
            dim_desc = f"Dimension table for {body.cube_name} cube"
            
            queries.append(f"""
                MERGE (__cy_t__:Table {{
                    db: '{escape_for_cypher(body.db_name)}',
                    schema: '{escape_for_cypher(body.dw_schema)}',
                    name: '{escape_for_cypher(dim_table)}'
                }})
                SET __cy_t__.table_type = 'DIMENSION',
                    __cy_t__.cube_name = '{escape_for_cypher(body.cube_name)}',
                    __cy_t__.description = '{escape_for_cypher(dim_desc)}',
                    __cy_t__.updated_at = datetime()
                RETURN __cy_t__.name AS name
            """)
            tables_created += 1
            
            queries.append(f"""
                MATCH (__cy_s__:Schema {{db: '{escape_for_cypher(body.db_name)}', name: '{escape_for_cypher(body.dw_schema)}'}})
                MATCH (__cy_t__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(body.dw_schema)}', name: '{escape_for_cypher(dim_table)}'}})
                MERGE (__cy_s__)-[:HAS_TABLE]->(__cy_t__)
            """)
            
            for col in dim.columns:
                col_fqn = f"{body.dw_schema}.{dim_table}.{col.name}".lower()
                col_desc = col.description or f"Column {col.name} in {dim_table}"
                
                queries.append(f"""
                    MATCH (__cy_t__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(body.dw_schema)}', name: '{escape_for_cypher(dim_table)}'}})
                    MERGE (__cy_c__:Column {{fqn: '{escape_for_cypher(col_fqn)}'}})
                    SET __cy_c__.name = '{escape_for_cypher(col.name)}',
                        __cy_c__.dtype = '{escape_for_cypher(col.dtype)}',
                        __cy_c__.description = '{escape_for_cypher(col_desc)}',
                        __cy_c__.is_pk = {str(col.is_pk).lower()},
                        __cy_c__.is_fk = {str(col.is_fk).lower()},
                        __cy_c__.updated_at = datetime()
                    MERGE (__cy_t__)-[:HAS_COLUMN]->(__cy_c__)
                    RETURN __cy_c__.name AS name
                """)
                columns_created += 1
            
            for src in dim.source_tables:
                src_parts = src.split(".")
                src_schema = src_parts[0] if len(src_parts) > 1 else "public"
                src_table = src_parts[-1]
                
                queries.append(f"""
                    MATCH (__cy_dw__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(body.dw_schema)}', name: '{escape_for_cypher(dim_table)}'}})
                    MATCH (__cy_src__:Table {{name: '{escape_for_cypher(src_table)}'}})
                    WHERE toLower(__cy_src__.schema) = toLower('{escape_for_cypher(src_schema)}')
                    MERGE (__cy_dw__)-[:DERIVED_FROM {{cube: '{escape_for_cypher(body.cube_name)}'}}]->(__cy_src__)
                """)
        
        # 3. 팩트 테이블 생성
        fact_table = body.fact_table.name
        fact_desc = f"Fact table for {body.cube_name} cube"
        
        queries.append(f"""
            MERGE (__cy_t__:Table {{
                db: '{escape_for_cypher(body.db_name)}',
                schema: '{escape_for_cypher(body.dw_schema)}',
                name: '{escape_for_cypher(fact_table)}'
            }})
            SET __cy_t__.table_type = 'FACT',
                __cy_t__.cube_name = '{escape_for_cypher(body.cube_name)}',
                __cy_t__.description = '{escape_for_cypher(fact_desc)}',
                __cy_t__.updated_at = datetime()
            RETURN __cy_t__.name AS name
        """)
        tables_created += 1
        
        queries.append(f"""
            MATCH (__cy_s__:Schema {{db: '{escape_for_cypher(body.db_name)}', name: '{escape_for_cypher(body.dw_schema)}'}})
            MATCH (__cy_t__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(body.dw_schema)}', name: '{escape_for_cypher(fact_table)}'}})
            MERGE (__cy_s__)-[:HAS_TABLE]->(__cy_t__)
        """)
        
        for col in body.fact_table.columns:
            col_fqn = f"{body.dw_schema}.{fact_table}.{col.name}".lower()
            col_desc = col.description or f"Column {col.name} in {fact_table}"
            
            queries.append(f"""
                MATCH (__cy_t__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(body.dw_schema)}', name: '{escape_for_cypher(fact_table)}'}})
                MERGE (__cy_c__:Column {{fqn: '{escape_for_cypher(col_fqn)}'}})
                SET __cy_c__.name = '{escape_for_cypher(col.name)}',
                    __cy_c__.dtype = '{escape_for_cypher(col.dtype)}',
                    __cy_c__.description = '{escape_for_cypher(col_desc)}',
                    __cy_c__.is_pk = {str(col.is_pk).lower()},
                    __cy_c__.is_fk = {str(col.is_fk).lower()},
                    __cy_c__.updated_at = datetime()
                MERGE (__cy_t__)-[:HAS_COLUMN]->(__cy_c__)
                RETURN __cy_c__.name AS name
            """)
            columns_created += 1
            
            if col.is_fk and col.fk_target_table:
                fk_parts = col.fk_target_table.split(".")
                fk_schema = fk_parts[0] if len(fk_parts) > 1 else body.dw_schema
                fk_table = fk_parts[-1]
                
                queries.append(f"""
                    MATCH (__cy_fact__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(body.dw_schema)}', name: '{escape_for_cypher(fact_table)}'}})
                    MATCH (__cy_dim__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(fk_schema)}', name: '{escape_for_cypher(fk_table)}'}})
                    MERGE (__cy_fact__)-[:FK_TO_TABLE {{column: '{escape_for_cypher(col.name)}'}}]->(__cy_dim__)
                """)
        
        for src in body.fact_table.source_tables:
            src_parts = src.split(".")
            src_schema = src_parts[0] if len(src_parts) > 1 else "public"
            src_table = src_parts[-1]
            
            queries.append(f"""
                MATCH (__cy_dw__:Table {{db: '{escape_for_cypher(body.db_name)}', schema: '{escape_for_cypher(body.dw_schema)}', name: '{escape_for_cypher(fact_table)}'}})
                MATCH (__cy_src__:Table {{name: '{escape_for_cypher(src_table)}'}})
                WHERE toLower(__cy_src__.schema) = toLower('{escape_for_cypher(src_schema)}')
                MERGE (__cy_dw__)-[:DERIVED_FROM {{cube: '{escape_for_cypher(body.cube_name)}'}}]->(__cy_src__)
            """)
        
        # 쿼리 실행
        logger.info("[API] DW 스타스키마 쿼리 실행 | queries=%d", len(queries))
        await client.execute_queries(queries)
        
        # 4. 벡터 임베딩 생성
        if body.create_embeddings and api_key:
            openai_client = AsyncOpenAI(api_key=api_key)
            embedding_client = EmbeddingClient(openai_client)
            
            # 테이블 임베딩
            table_query = f"""
                MATCH (__cy_t__:Table)
                WHERE __cy_t__.schema = '{escape_for_cypher(body.dw_schema)}'
                  AND __cy_t__.cube_name = '{escape_for_cypher(body.cube_name)}'
                  AND __cy_t__.description IS NOT NULL
                RETURN elementId(__cy_t__) AS tid, __cy_t__.name AS name, __cy_t__.description AS description
            """
            results = await client.execute_queries([table_query])
            tables = results[0] if results else []
            
            for item in tables:
                text = embedding_client.format_table_text(
                    table_name=item.get("name", ""),
                    description=item.get("description", "")
                )
                vector = await embedding_client.embed_text(text)
                
                if vector:
                    set_query = f"""
                        MATCH (__cy_t__)
                        WHERE elementId(__cy_t__) = '{item['tid']}'
                        SET __cy_t__.vector = {vector}, __cy_t__.embedding_updated = datetime()
                    """
                    await client.execute_queries([set_query])
                    embeddings_created += 1
            
            # 컬럼 임베딩
            column_query = f"""
                MATCH (__cy_t__:Table)-[:HAS_COLUMN]->(__cy_c__:Column)
                WHERE __cy_t__.schema = '{escape_for_cypher(body.dw_schema)}'
                  AND __cy_t__.cube_name = '{escape_for_cypher(body.cube_name)}'
                  AND __cy_c__.description IS NOT NULL
                RETURN elementId(__cy_c__) AS cid, __cy_c__.name AS column_name, __cy_t__.name AS table_name,
                       coalesce(__cy_c__.dtype, '') AS dtype, __cy_c__.description AS description
            """
            results = await client.execute_queries([column_query])
            columns = results[0] if results else []
            
            texts = []
            for item in columns:
                text = embedding_client.format_column_text(
                    column_name=item.get("column_name", ""),
                    table_name=item.get("table_name", ""),
                    dtype=item.get("dtype", ""),
                    description=item.get("description", "")
                )
                texts.append(text)
            
            if texts:
                vectors = await embedding_client.embed_batch(texts)
                for item, vector in zip(columns, vectors):
                    if vector:
                        set_query = f"""
                            MATCH (__cy_c__)
                            WHERE elementId(__cy_c__) = '{item['cid']}'
                            SET __cy_c__.vector = {vector}, __cy_c__.embedding_updated = datetime()
                        """
                        await client.execute_queries([set_query])
                        embeddings_created += 1
        
        logger.info(
            "[API] DW 스타스키마 등록 완료 | tables=%d | columns=%d | embeddings=%d",
            tables_created, columns_created, embeddings_created
        )
        
        return {
            "success": True,
            "message": f"DW 스타스키마 '{body.cube_name}' 등록 완료",
            "tables_created": tables_created,
            "columns_created": columns_created,
            "embeddings_created": embeddings_created,
            "cube_name": body.cube_name,
            "dw_schema": body.dw_schema
        }
    
    except Exception as e:
        logger.error("[API] DW 스타스키마 등록 실패: %s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.delete("/schema/dw-tables/{cube_name}")
async def delete_dw_star_schema(
    request: Request,
    cube_name: str,
    dw_schema: str = "dw",
    db_name: str = "postgres"
):
    """DW 스타스키마 테이블/컬럼을 Neo4j에서 삭제"""
    logger.info("[API] DW 스타스키마 삭제 | cube=%s | schema=%s", cube_name, dw_schema)
    
    client = Neo4jClient()
    
    try:
        delete_queries = [
            f"""
                MATCH (__cy_t__:Table {{cube_name: '{escape_for_cypher(cube_name)}', schema: '{escape_for_cypher(dw_schema)}'}})-[:HAS_COLUMN]->(__cy_c__:Column)
                DETACH DELETE __cy_c__
            """,
            f"""
                MATCH (__cy_t__:Table {{cube_name: '{escape_for_cypher(cube_name)}', schema: '{escape_for_cypher(dw_schema)}'}})
                DETACH DELETE __cy_t__
            """
        ]
        
        await client.execute_queries(delete_queries)
        
        logger.info("[API] DW 스타스키마 삭제 완료 | cube=%s", cube_name)
        
        return {
            "success": True,
            "message": f"DW 스타스키마 '{cube_name}' 삭제 완료",
            "cube_name": cube_name,
            "dw_schema": dw_schema
        }
    
    except Exception as e:
        logger.error("[API] DW 스타스키마 삭제 실패: %s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()

