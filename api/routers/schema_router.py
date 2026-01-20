"""스키마 API 라우터

테이블/컬럼 스키마 관련 API 엔드포인트.
"""

import logging
from typing import Optional, List

from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel

from clients.neo4j_client import Neo4jClient
from config.settings import settings
from util.stream_utils import build_error_body
from util.utility_tool import escape_for_cypher


router = APIRouter(prefix=settings.api_prefix, tags=["schema"])
logger = logging.getLogger(__name__)


# =============================================================================
# 요청/응답 모델
# =============================================================================

class SchemaTableInfo(BaseModel):
    """테이블 정보"""
    name: str
    table_schema: str
    description: str
    description_source: Optional[str] = ""
    analyzed_description: Optional[str] = ""
    column_count: int


class SchemaColumnInfo(BaseModel):
    """컬럼 정보"""
    name: str
    table_name: str
    dtype: str
    nullable: bool
    description: str
    description_source: Optional[str] = ""
    analyzed_description: Optional[str] = ""


class SchemaRelationshipInfo(BaseModel):
    """테이블 관계 정보"""
    from_table: str
    from_schema: str
    from_column: str
    to_table: str
    to_schema: str
    to_column: str
    relationship_type: str
    description: str


class AddRelationshipRequest(BaseModel):
    """관계 추가 요청"""
    from_table: str
    from_schema: str = ""
    from_column: str
    to_table: str
    to_schema: str = ""
    to_column: str
    relationship_type: str = "FK_TO_TABLE"
    description: str = ""


class SemanticSearchRequest(BaseModel):
    """시멘틱 검색 요청"""
    query: str
    limit: int = 10


class TableDescriptionUpdateRequest(BaseModel):
    """테이블 설명 업데이트 요청"""
    name: str
    schema: str = "public"
    description: Optional[str] = None


class ColumnDescriptionUpdateRequest(BaseModel):
    """컬럼 설명 업데이트 요청"""
    table_name: str
    table_schema: str = "public"
    column_name: str
    description: Optional[str] = None


class VectorizeRequest(BaseModel):
    """벡터라이징 요청"""
    db_name: Optional[str] = "postgres"
    schema: Optional[str] = None
    include_tables: bool = True
    include_columns: bool = True
    reembed_existing: bool = False
    batch_size: int = 100


class ProcedureReferenceInfo(BaseModel):
    """프로시저 참조 정보"""
    procedure_name: str
    procedure_type: str
    start_line: int
    access_type: str
    statement_type: Optional[str] = None
    statement_line: Optional[int] = None
    file_name: Optional[str] = None
    file_directory: Optional[str] = None


class StatementSummaryInfo(BaseModel):
    """Statement 요약 정보"""
    start_line: int
    end_line: Optional[int] = None
    statement_type: str
    summary: Optional[str] = None
    ai_description: Optional[str] = None


# =============================================================================
# 시멘틱 검색 API
# =============================================================================

@router.post("/schema/semantic-search")
async def semantic_search_tables(
    request: Request,
    body: SemanticSearchRequest
):
    """시멘틱 검색: 테이블 설명의 의미적 유사도 기반 검색"""
    api_key = request.headers.get("X-API-Key") or settings.llm.api_key
    
    if not api_key:
        logger.warning("[API] 시멘틱 검색: API 키 없음")
        raise HTTPException(400, {"error": "OpenAI API 키가 필요합니다."})
    
    logger.info("[API] 시멘틱 검색 요청 | query=%s", body.query[:50])
    
    try:
        import numpy as np
        from openai import AsyncOpenAI
    except ImportError as e:
        logger.error("[API] 시멘틱 검색: 필수 라이브러리 미설치 - %s", e)
        raise HTTPException(500, {"error": f"필수 라이브러리가 설치되지 않았습니다: {e}"})
    
    client = Neo4jClient()
    
    try:
        openai_client = AsyncOpenAI(api_key=api_key)
    except Exception as e:
        logger.error("[API] OpenAI 클라이언트 초기화 실패: %s", e)
        raise HTTPException(400, {"error": f"OpenAI API 키가 유효하지 않습니다: {e}"})
    
    try:
        cypher_query = """
            MATCH (__cy_t__:Table)
            WHERE __cy_t__.description IS NOT NULL AND __cy_t__.description <> ''
            RETURN __cy_t__.name AS name,
                   __cy_t__.schema AS schema,
                   __cy_t__.description AS description
            ORDER BY __cy_t__.name
            LIMIT 200
        """
        
        results = await client.execute_queries([cypher_query])
        records = results[0] if results else []
        
        if not records:
            return []
        
        # 쿼리 임베딩 생성
        try:
            query_response = await openai_client.embeddings.create(
                model="text-embedding-3-small",
                input=body.query
            )
            query_embedding = np.array(query_response.data[0].embedding)
        except Exception as e:
            logger.error("[API] 쿼리 임베딩 생성 실패: %s", e)
            raise HTTPException(500, {"error": f"임베딩 생성 실패: {e}"})
        
        # 테이블 설명 임베딩
        descriptions = [r.get("description", "no description")[:500] for r in records]
        
        try:
            desc_response = await openai_client.embeddings.create(
                model="text-embedding-3-small",
                input=descriptions
            )
        except Exception as e:
            logger.error("[API] 설명 임베딩 생성 실패: %s", e)
            raise HTTPException(500, {"error": f"설명 임베딩 생성 실패: {e}"})
        
        # 유사도 계산
        results_with_similarity = []
        for i, record in enumerate(records):
            desc_embedding = np.array(desc_response.data[i].embedding)
            norm_product = np.linalg.norm(query_embedding) * np.linalg.norm(desc_embedding)
            similarity = float(np.dot(query_embedding, desc_embedding) / norm_product) if norm_product else 0.0
            
            results_with_similarity.append({
                "name": record["name"],
                "schema": record["schema"] or "public",
                "description": record["description"][:200],
                "similarity": round(similarity, 4)
            })
        
        results_with_similarity.sort(key=lambda x: x["similarity"], reverse=True)
        filtered_results = [r for r in results_with_similarity[:body.limit] if r["similarity"] >= 0.3]
        
        logger.info("[API] 시멘틱 검색 완료 | query=%s | results=%d", 
                    body.query[:30], len(filtered_results))
        
        return filtered_results
    
    except Exception as e:
        logger.error("[API] 시멘틱 검색 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


# =============================================================================
# 테이블/컬럼 조회 API
# =============================================================================

@router.get("/schema/tables", response_model=List[SchemaTableInfo])
async def list_schema_tables(
    request: Request,
    search: Optional[str] = None,
    schema: Optional[str] = None,
    limit: int = 100
):
    """Neo4j에서 테이블 목록 조회"""
    logger.info("[API] 테이블 목록 조회")
    
    client = Neo4jClient()
    try:
        where_conditions = []
        
        if schema:
            where_conditions.append(f"__cy_t__.schema = '{escape_for_cypher(schema)}'")
        
        if search:
            search_escaped = escape_for_cypher(search)
            where_conditions.append(
                f"(toLower(__cy_t__.name) CONTAINS toLower('{search_escaped}') "
                f"OR toLower(__cy_t__.description) CONTAINS toLower('{search_escaped}'))"
            )
        
        where_clause = " AND ".join(where_conditions) if where_conditions else "true"
        
        query = f"""
            MATCH (__cy_t__:Table)
            WHERE {where_clause}
            OPTIONAL MATCH (__cy_t__)-[:HAS_COLUMN]->(__cy_c__:Column)
            WITH __cy_t__, count(__cy_c__) AS col_count
            RETURN __cy_t__.name AS name,
                   __cy_t__.schema AS schema,
                   __cy_t__.description AS description,
                   __cy_t__.description_source AS description_source,
                   __cy_t__.analyzed_description AS analyzed_description,
                   col_count AS column_count
            ORDER BY __cy_t__.name
            LIMIT {limit}
        """
        
        results = await client.execute_queries([query])
        records = results[0] if results else []
        
        tables = [
            SchemaTableInfo(
                name=r["name"],
                table_schema=r["schema"] or "",
                description=r["description"] or "",
                description_source=r["description_source"] or "",
                analyzed_description=r["analyzed_description"] or "",
                column_count=r["column_count"] or 0
            )
            for r in records
        ]
        
        logger.info("[API] 테이블 목록 조회 완료 | count=%d", len(tables))
        return tables
    
    except Exception as e:
        logger.error("[API] 테이블 목록 조회 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.get("/schema/tables/{table_name}/columns", response_model=List[SchemaColumnInfo])
async def list_table_columns(
    request: Request,
    table_name: str,
    schema: str = ""
):
    """테이블의 컬럼 목록 조회"""
    logger.info("[API] 컬럼 목록 조회 | table=%s", table_name)
    
    client = Neo4jClient()
    try:
        where_conditions = [f"__cy_t__.name = '{escape_for_cypher(table_name)}'"]
        
        if schema:
            where_conditions.append(f"__cy_t__.schema = '{escape_for_cypher(schema)}'")
        
        where_clause = " AND ".join(where_conditions)
        
        query = f"""
            MATCH (__cy_t__:Table)-[:HAS_COLUMN]->(__cy_c__:Column)
            WHERE {where_clause}
            RETURN __cy_c__.name AS name,
                   __cy_t__.name AS table_name,
                   __cy_c__.dtype AS dtype,
                   __cy_c__.nullable AS nullable,
                   __cy_c__.description AS description,
                   __cy_c__.description_source AS description_source,
                   __cy_c__.analyzed_description AS analyzed_description
            ORDER BY __cy_c__.name
        """
        
        results = await client.execute_queries([query])
        records = results[0] if results else []
        
        columns = [
            SchemaColumnInfo(
                name=r["name"],
                table_name=r["table_name"],
                dtype=r["dtype"] or "unknown",
                nullable=r.get("nullable", True),
                description=r["description"] or "",
                description_source=r.get("description_source") or "",
                analyzed_description=r.get("analyzed_description") or ""
            )
            for r in records
        ]
        
        logger.info("[API] 컬럼 목록 조회 완료 | count=%d", len(columns))
        return columns
    
    except Exception as e:
        logger.error("[API] 컬럼 목록 조회 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


# =============================================================================
# 테이블 관계 API
# =============================================================================

@router.get("/schema/relationships")
async def list_schema_relationships(request: Request):
    """테이블 관계(FK) 목록 조회"""
    logger.info("[API] 관계 목록 조회")
    
    client = Neo4jClient()
    try:
        query = """
            MATCH (__cy_t1__:Table)-[__cy_r__:FK_TO_TABLE]->(__cy_t2__:Table)
            WHERE __cy_r__.source = 'user'
            RETURN __cy_t1__.name AS from_table,
                   __cy_t1__.schema AS from_schema,
                   __cy_r__.sourceColumn AS from_column,
                   __cy_t2__.name AS to_table,
                   __cy_t2__.schema AS to_schema,
                   __cy_r__.targetColumn AS to_column,
                   __cy_r__.type AS relationship_type,
                   __cy_r__.description AS description
            ORDER BY from_table, to_table
        """
        
        results = await client.execute_queries([query])
        records = results[0] if results else []
        
        relationships = [
            {
                "from_table": r["from_table"],
                "from_schema": r["from_schema"] or "",
                "from_column": r["from_column"] or "",
                "to_table": r["to_table"],
                "to_schema": r["to_schema"] or "",
                "to_column": r["to_column"] or "",
                "relationship_type": r["relationship_type"] or "many_to_one",
                "description": r["description"] or ""
            }
            for r in records
        ]
        
        logger.info("[API] 관계 목록 조회 완료 | count=%d", len(relationships))
        return {"relationships": relationships}
    
    except Exception as e:
        logger.error("[API] 관계 목록 조회 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.post("/schema/relationships")
async def add_schema_relationship(
    request: Request,
    body: AddRelationshipRequest
):
    """테이블 관계 추가"""
    logger.info("[API] 관계 추가 | %s.%s -> %s.%s",
                body.from_table, body.from_column, body.to_table, body.to_column)
    
    client = Neo4jClient()
    try:
        query = f"""
            MATCH (__cy_t1__:Table {{name: '{escape_for_cypher(body.from_table)}'}})
            MATCH (__cy_t2__:Table {{name: '{escape_for_cypher(body.to_table)}'}})
            MERGE (__cy_t1__)-[__cy_r__:FK_TO_TABLE {{
                sourceColumn: '{escape_for_cypher(body.from_column)}',
                targetColumn: '{escape_for_cypher(body.to_column)}'
            }}]->(__cy_t2__)
            SET __cy_r__.type = '{escape_for_cypher(body.relationship_type)}',
                __cy_r__.source = 'user',
                __cy_r__.description = '{escape_for_cypher(body.description)}',
                __cy_r__.created_at = datetime()
            RETURN count(__cy_r__) AS count
        """
        
        await client.execute_queries([query])
        
        logger.info("[API] 관계 추가 완료")
        return {"success": True, "message": "관계가 추가되었습니다."}
    
    except Exception as e:
        logger.error("[API] 관계 추가 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.delete("/schema/relationships")
async def delete_schema_relationship(
    request: Request,
    from_table: str,
    from_column: str,
    to_table: str,
    to_column: str
):
    """테이블 관계 삭제"""
    logger.info("[API] 관계 삭제 | %s.%s -> %s.%s",
                from_table, from_column, to_table, to_column)
    
    client = Neo4jClient()
    try:
        query = f"""
            MATCH (__cy_t1__:Table {{name: '{escape_for_cypher(from_table)}'}})-
                  [__cy_r__:FK_TO_TABLE {{sourceColumn: '{escape_for_cypher(from_column)}', targetColumn: '{escape_for_cypher(to_column)}', source: 'user'}}]->
                  (__cy_t2__:Table {{name: '{escape_for_cypher(to_table)}'}})
            DELETE __cy_r__
            RETURN count(__cy_r__) AS count
        """
        
        await client.execute_queries([query])
        
        logger.info("[API] 관계 삭제 완료")
        return {"success": True, "message": "관계가 삭제되었습니다."}
    
    except Exception as e:
        logger.error("[API] 관계 삭제 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


# =============================================================================
# 테이블/컬럼 참조 조회 API
# =============================================================================

@router.get("/schema/tables/{table_name}/references")
async def get_table_references(
    request: Request,
    table_name: str,
    schema: str = "",
    column_name: Optional[str] = None
):
    """테이블이 참조된 프로시저 목록 조회"""
    logger.info("[API] 테이블 참조 조회 | table=%s", table_name)
    
    client = Neo4jClient()
    try:
        table_conditions = [f"__cy_t__.name = '{escape_for_cypher(table_name)}'"]
        if schema:
            table_conditions.append(f"__cy_t__.schema = '{escape_for_cypher(schema)}'")
        
        table_where = " AND ".join(table_conditions)
        
        query = f"""
            MATCH (__cy_t__:Table)
            WHERE {table_where}
            MATCH (__cy_s__)-[__cy_rel__:FROM|WRITES]->(__cy_t__)
            OPTIONAL MATCH (__cy_s__)<-[:PARENT_OF*]-(__cy_proc__)
            WHERE __cy_proc__:PROCEDURE OR __cy_proc__:FUNCTION
            OPTIONAL MATCH (__cy_file__:FILE)-[:CONTAINS]->(__cy_proc__)
            RETURN DISTINCT 
                COALESCE(__cy_proc__.name, __cy_s__.name) AS procedure_name,
                COALESCE(labels(__cy_proc__)[0], labels(__cy_s__)[0]) AS procedure_type,
                COALESCE(__cy_proc__.startLine, __cy_s__.startLine) AS start_line,
                type(__cy_rel__) AS access_type,
                labels(__cy_s__)[0] AS statement_type,
                __cy_s__.startLine AS statement_line,
                __cy_file__.file_name AS file_name,
                __cy_file__.directory AS file_directory
            ORDER BY procedure_name, statement_line
        """
        
        results = await client.execute_queries([query])
        records = results[0] if results else []
        
        references = [
            ProcedureReferenceInfo(
                procedure_name=r["procedure_name"] or "",
                procedure_type=r["procedure_type"] or "",
                start_line=r["start_line"] or 0,
                access_type=r["access_type"] or "",
                statement_type=r["statement_type"],
                statement_line=r["statement_line"],
                file_name=r.get("file_name"),
                file_directory=r.get("file_directory")
            )
            for r in records
        ]
        
        logger.info("[API] 테이블 참조 조회 완료 | table=%s | count=%d", table_name, len(references))
        return {"references": references}
    
    except Exception as e:
        logger.error("[API] 테이블 참조 조회 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.get("/schema/procedures/{procedure_name}/statements")
async def get_procedure_statements(
    request: Request,
    procedure_name: str,
    file_directory: Optional[str] = None
):
    """프로시저의 모든 Statement 조회"""
    logger.info("[API] 프로시저 Statement 조회 | proc=%s", procedure_name)
    
    client = Neo4jClient()
    try:
        proc_conditions = [f"__cy_proc__.name = '{escape_for_cypher(procedure_name)}'"]
        if file_directory:
            proc_conditions.append(f"__cy_proc__.directory = '{escape_for_cypher(file_directory)}'")
        
        proc_where = " AND ".join(proc_conditions)
        
        query = f"""
            MATCH (__cy_proc__)
            WHERE (__cy_proc__:PROCEDURE OR __cy_proc__:FUNCTION) AND {proc_where}
            OPTIONAL MATCH (__cy_proc__)-[:PARENT_OF*]->(__cy_s__)
            RETURN DISTINCT
                __cy_s__.startLine AS start_line,
                __cy_s__.endLine AS end_line,
                labels(__cy_s__)[0] AS statement_type,
                __cy_s__.summary AS summary,
                __cy_s__.ai_description AS ai_description
            ORDER BY __cy_s__.startLine
        """
        
        results = await client.execute_queries([query])
        records = results[0] if results else []
        
        statements = [
            StatementSummaryInfo(
                start_line=r["start_line"] or 0,
                end_line=r.get("end_line"),
                statement_type=r["statement_type"] or "",
                summary=r.get("summary"),
                ai_description=r.get("ai_description")
            )
            for r in records
            if r["start_line"]
        ]
        
        logger.info("[API] 프로시저 Statement 조회 완료 | proc=%s | count=%d", procedure_name, len(statements))
        return {"statements": statements}
    
    except Exception as e:
        logger.error("[API] 프로시저 Statement 조회 실패 | error=%s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


# =============================================================================
# 설명 업데이트 및 벡터라이징 API
# =============================================================================

@router.put("/schema/tables/{table_name}/description")
async def update_table_description(
    table_name: str,
    request: Request,
    body: TableDescriptionUpdateRequest
):
    """테이블 설명 업데이트 및 임베딩 재생성"""
    from openai import AsyncOpenAI
    from clients.embedding_client import EmbeddingClient
    
    api_key = request.headers.get("X-API-Key") or settings.llm.api_key
    
    logger.info("[API] 테이블 설명 업데이트 | table=%s.%s", body.schema, table_name)
    
    client = Neo4jClient()
    try:
        # 테이블 정보 조회
        info_query = f"""
            MATCH (__cy_t__:Table {{name: '{escape_for_cypher(table_name)}', schema: '{escape_for_cypher(body.schema)}'}})
            OPTIONAL MATCH (__cy_t__)-[:HAS_COLUMN]->(__cy_c__:Column)
            RETURN __cy_t__.name AS name, __cy_t__.schema AS schema, collect(__cy_c__.name) AS columns
        """
        
        results = await client.execute_queries([info_query])
        records = results[0] if results else []
        
        if not records:
            raise HTTPException(404, "테이블을 찾을 수 없습니다")
        
        table_info = records[0]
        columns = table_info.get("columns", [])
        
        # 임베딩 생성
        embedding = None
        if api_key and body.description:
            try:
                openai_client = AsyncOpenAI(api_key=api_key)
                embedding_client = EmbeddingClient(openai_client)
                embed_text = embedding_client.format_table_text(
                    table_name=table_name,
                    description=body.description or "",
                    columns=columns
                )
                embedding = await embedding_client.embed_text(embed_text)
            except Exception as e:
                logger.warning("[API] 테이블 '%s' 임베딩 생성 실패: %s", table_name, e)
        
        # 설명 업데이트
        escaped_desc = escape_for_cypher(body.description or "")
        if embedding:
            update_query = f"""
                MATCH (__cy_t__:Table {{name: '{escape_for_cypher(table_name)}', schema: '{escape_for_cypher(body.schema)}'}})
                SET __cy_t__.description = '{escaped_desc}', __cy_t__.description_source = 'user', __cy_t__.vector = {embedding}, __cy_t__.updated_at = datetime()
                RETURN __cy_t__.name AS name, __cy_t__.description AS description
            """
        else:
            update_query = f"""
                MATCH (__cy_t__:Table {{name: '{escape_for_cypher(table_name)}', schema: '{escape_for_cypher(body.schema)}'}})
                SET __cy_t__.description = '{escaped_desc}', __cy_t__.description_source = 'user'
                RETURN __cy_t__.name AS name, __cy_t__.description AS description
            """
        
        results = await client.execute_queries([update_query])
        records = results[0] if results else []
        
        if not records:
            raise HTTPException(404, "테이블을 찾을 수 없습니다")
        
        return {
            "message": "테이블 설명 업데이트 완료" + (" (임베딩 포함)" if embedding else ""),
            "data": records[0],
            "embedding_updated": embedding is not None
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[API] 테이블 설명 업데이트 실패: %s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.put("/schema/tables/{table_name}/columns/{column_name}/description")
async def update_column_description(
    table_name: str,
    column_name: str,
    request: Request,
    body: ColumnDescriptionUpdateRequest
):
    """컬럼 설명 업데이트 및 임베딩 재생성"""
    from openai import AsyncOpenAI
    from clients.embedding_client import EmbeddingClient
    
    api_key = request.headers.get("X-API-Key") or settings.llm.api_key
    
    logger.info("[API] 컬럼 설명 업데이트 | column=%s.%s.%s", body.table_schema, table_name, column_name)
    
    client = Neo4jClient()
    try:
        # 컬럼 정보 조회
        info_query = f"""
            MATCH (__cy_t__:Table {{name: '{escape_for_cypher(table_name)}', schema: '{escape_for_cypher(body.table_schema)}'}})-[:HAS_COLUMN]->(__cy_c__:Column {{name: '{escape_for_cypher(column_name)}'}})
            RETURN __cy_c__.name AS name, __cy_c__.dtype AS dtype
        """
        
        results = await client.execute_queries([info_query])
        records = results[0] if results else []
        
        if not records:
            raise HTTPException(404, "컬럼을 찾을 수 없습니다")
        
        col_info = records[0]
        dtype = col_info.get("dtype", "unknown")
        
        # 임베딩 생성
        embedding = None
        if api_key and body.description:
            try:
                openai_client = AsyncOpenAI(api_key=api_key)
                embedding_client = EmbeddingClient(openai_client)
                embed_text = embedding_client.format_column_text(
                    column_name=column_name,
                    table_name=table_name,
                    dtype=dtype or "",
                    description=body.description or ""
                )
                embedding = await embedding_client.embed_text(embed_text)
            except Exception as e:
                logger.warning("[API] 컬럼 '%s.%s' 임베딩 생성 실패: %s", table_name, column_name, e)
        
        # 설명 업데이트
        escaped_desc = escape_for_cypher(body.description or "")
        if embedding:
            update_query = f"""
                MATCH (__cy_t__:Table {{name: '{escape_for_cypher(table_name)}', schema: '{escape_for_cypher(body.table_schema)}'}})-[:HAS_COLUMN]->(__cy_c__:Column {{name: '{escape_for_cypher(column_name)}'}})
                SET __cy_c__.description = '{escaped_desc}', __cy_c__.description_source = 'user', __cy_c__.vector = {embedding}, __cy_c__.updated_at = datetime()
                RETURN __cy_c__.name AS name, __cy_c__.description AS description
            """
        else:
            update_query = f"""
                MATCH (__cy_t__:Table {{name: '{escape_for_cypher(table_name)}', schema: '{escape_for_cypher(body.table_schema)}'}})-[:HAS_COLUMN]->(__cy_c__:Column {{name: '{escape_for_cypher(column_name)}'}})
                SET __cy_c__.description = '{escaped_desc}', __cy_c__.description_source = 'user'
                RETURN __cy_c__.name AS name, __cy_c__.description AS description
            """
        
        results = await client.execute_queries([update_query])
        records = results[0] if results else []
        
        if not records:
            raise HTTPException(404, "컬럼을 찾을 수 없습니다")
        
        return {
            "message": "컬럼 설명 업데이트 완료" + (" (임베딩 포함)" if embedding else ""),
            "data": records[0],
            "embedding_updated": embedding is not None
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[API] 컬럼 설명 업데이트 실패: %s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()


@router.post("/schema/vectorize")
async def vectorize_schema(
    request: Request,
    body: VectorizeRequest
):
    """테이블/컬럼 벡터라이징"""
    from openai import AsyncOpenAI
    from clients.embedding_client import EmbeddingClient
    
    api_key = request.headers.get("X-API-Key") or settings.llm.api_key
    
    if not api_key:
        raise HTTPException(400, "OpenAI API 키가 필요합니다")
    
    logger.info("[API] 벡터라이징 시작 | schema=%s", body.schema)
    
    openai_client = AsyncOpenAI(api_key=api_key)
    embedding_client = EmbeddingClient(openai_client)
    client = Neo4jClient()
    
    total_tables = 0
    total_columns = 0
    
    try:
        # 테이블 벡터라이징
        if body.include_tables:
            where_parts = []
            if body.schema:
                where_parts.append(f"toLower(__cy_t__.schema) = toLower('{escape_for_cypher(body.schema)}')")
            if not body.reembed_existing:
                where_parts.append("(__cy_t__.vector IS NULL OR size(__cy_t__.vector) = 0)")
            where_parts.append("(__cy_t__.description IS NOT NULL OR __cy_t__.analyzed_description IS NOT NULL)")
            
            where_clause = " AND ".join(where_parts) if where_parts else "true"
            
            table_query = f"""
                MATCH (__cy_t__:Table)
                WHERE {where_clause}
                RETURN elementId(__cy_t__) AS tid, __cy_t__.name AS name, __cy_t__.schema AS schema,
                       trim(
                         coalesce(__cy_t__.description, '') + 
                         CASE WHEN __cy_t__.analyzed_description IS NOT NULL AND __cy_t__.analyzed_description <> '' 
                              THEN ' | AI 분석: ' + __cy_t__.analyzed_description 
                              ELSE '' 
                         END
                       ) AS description
                ORDER BY __cy_t__.schema, __cy_t__.name
            """
            
            results = await client.execute_queries([table_query])
            tables = results[0] if results else []
            
            for item in tables:
                description = item.get("description", "") or ""
                if not description:
                    continue
                
                text = embedding_client.format_table_text(
                    table_name=item.get("name", ""),
                    description=description
                )
                vector = await embedding_client.embed_text(text)
                
                if vector:
                    set_query = f"""
                        MATCH (__cy_t__)
                        WHERE elementId(__cy_t__) = '{item['tid']}'
                        SET __cy_t__.vector = {vector}, __cy_t__.updated_at = datetime()
                    """
                    await client.execute_queries([set_query])
                    total_tables += 1
        
        # 컬럼 벡터라이징
        if body.include_columns:
            where_parts = []
            if body.schema:
                where_parts.append(f"toLower(__cy_t__.schema) = toLower('{escape_for_cypher(body.schema)}')")
            if not body.reembed_existing:
                where_parts.append("(__cy_c__.embedding IS NULL OR size(__cy_c__.embedding) = 0)")
            where_parts.append("(__cy_c__.description IS NOT NULL OR __cy_c__.analyzed_description IS NOT NULL)")
            
            where_clause = " AND ".join(where_parts) if where_parts else "true"
            
            column_query = f"""
                MATCH (__cy_t__:Table)-[:HAS_COLUMN]->(__cy_c__:Column)
                WHERE {where_clause}
                RETURN elementId(__cy_c__) AS cid, __cy_c__.name AS column_name, __cy_t__.name AS table_name,
                       coalesce(__cy_c__.dtype, '') AS dtype,
                       trim(
                         coalesce(__cy_c__.description, '') + 
                         CASE WHEN __cy_c__.analyzed_description IS NOT NULL AND __cy_c__.analyzed_description <> '' 
                              THEN ' | AI 분석: ' + __cy_c__.analyzed_description 
                              ELSE '' 
                         END
                       ) AS description
                ORDER BY __cy_t__.schema, __cy_t__.name, __cy_c__.name
            """
            
            results = await client.execute_queries([column_query])
            columns = results[0] if results else []
            
            batch_size = max(1, body.batch_size)
            for i in range(0, len(columns), batch_size):
                batch = columns[i:i + batch_size]
                texts = []
                
                for item in batch:
                    text = embedding_client.format_column_text(
                        column_name=item.get("column_name", ""),
                        table_name=item.get("table_name", ""),
                        dtype=item.get("dtype", ""),
                        description=item.get("description", "")
                    )
                    texts.append(text)
                
                vectors = await embedding_client.embed_batch(texts)
                
                for item, vector in zip(batch, vectors):
                    if vector:
                        set_query = f"""
                            MATCH (__cy_c__)
                            WHERE elementId(__cy_c__) = '{item['cid']}'
                            SET __cy_c__.vector = {vector}, __cy_c__.updated_at = datetime()
                        """
                        await client.execute_queries([set_query])
                        total_columns += 1
        
        logger.info("[API] 벡터라이징 완료 | tables=%d | columns=%d", total_tables, total_columns)
        
        return {
            "message": "벡터라이징 완료",
            "status": "success",
            "tables_vectorized": total_tables,
            "columns_vectorized": total_columns
        }
    
    except Exception as e:
        logger.error("[API] 벡터라이징 실패: %s", e)
        raise HTTPException(500, build_error_body(e))
    finally:
        await client.close()
