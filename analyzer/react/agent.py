"""React Agent - DB 의심노드 기반 테이블 관계 분석 (언어 중립적)

모든 언어(PL/SQL, Java, Kotlin, Python 등)에서 공통으로 사용.
목적: DB 의심노드에서 테이블 관계를 식별하고 Cypher 쿼리로 저장

지원 언어별 패턴:
- PL/SQL: SELECT/INSERT/UPDATE/DELETE/MERGE 문
- Java/Kotlin: JPA Repository, JDBC Template, MyBatis
- Python: SQLAlchemy, Django ORM, Raw SQL

흐름:
1. DB 의심노드 수집 (DbSuspectStore에서)
2. summary에서 테이블/컬럼 추출
3. 벡터 검색으로 관련 테이블/컬럼 조회
4. Cypher 쿼리 생성 (MERGE 사용)
5. Neo4j에 관계 저장
"""

import asyncio
import logging
from typing import List, Dict, Any, Optional, AsyncGenerator

from clients.neo4j_client import Neo4jClient
from analyzer.react.state import ReactState, ReactPhase, TableRelation, react_state
from analyzer.react.tools.extract_tool import (
    extract_tables_from_summary,
    extract_columns_from_summary,
    extract_dml_type,
)
from store.db_suspect_store import DbSuspectStore, DbSuspectNode, db_suspect_store
from config.settings import settings
from util.stream_utils import emit_message
from util.utility_tool import log_process, escape_for_cypher


logger = logging.getLogger(__name__)


class ReactAgent:
    """ReAct Agent for DB Suspect Node Analysis (언어 중립적)
    
    모든 언어에서 DB 의심노드를 분석하여 테이블 관계를 추론합니다.
    
    지원 관계 유형:
    - READS_FROM: SELECT, find(), query() 등
    - WRITES_TO: INSERT, UPDATE, DELETE, save(), delete() 등
    - FK_TO_TABLE: 외래키 관계
    - REFERENCES: 일반 참조 관계
    """
    
    def __init__(
        self,
        client: Neo4jClient,
        api_key: Optional[str] = None,
        store: Optional[DbSuspectStore] = None,
    ):
        self.client = client
        self.api_key = api_key or settings.llm.api_key
        self.store = store or db_suspect_store
        self.state = react_state
        self._lock = asyncio.Lock()
    
    async def run(self) -> AsyncGenerator[bytes, None]:
        """React Agent 실행
        
        Yields:
            진행 상황 메시지 (bytes)
        """
        self.state.reset()
        
        # Step 1: DB 의심노드 수집
        self.state.phase = ReactPhase.COLLECTING
        log_process("REACT", "COLLECT", "DB 의심노드 수집 시작")
        nodes = self.store.get_all_nodes()
        self.state.db_suspect_count = len(nodes)
        
        if not nodes:
            log_process("REACT", "COLLECT", "DB 의심노드 없음 → React Framework 건너뜀")
            yield emit_message("   ℹ️ DB 의심노드가 없습니다")
            self.state.phase = ReactPhase.COMPLETED
            return
        
        log_process("REACT", "COLLECT", f"DB 의심노드 수집 완료: {len(nodes)}개")
        yield emit_message(f"   📋 DB 의심노드 {len(nodes)}개 수집 완료")
        
        # Step 2: 테이블 관계 분석
        self.state.phase = ReactPhase.ANALYZING
        log_process("REACT", "ANALYZE", f"테이블 관계 분석 시작: {len(nodes)}개 노드")
        yield emit_message("   🔍 테이블 관계 분석 중...")
        
        for idx, node in enumerate(nodes, 1):
            try:
                log_process(
                    "REACT", "ANALYZE",
                    f"[{idx}/{len(nodes)}] 노드 분석 시작: {node.file_name} "
                    f"(라인 {node.start_line}~{node.end_line}, 타입: {node.node_type})"
                )
                
                relations = await self._analyze_node(node)
                
                if relations:
                    log_process(
                        "REACT", "ANALYZE",
                        f"[{idx}/{len(nodes)}] 노드 분석 완료: {len(relations)}개 관계 식별 "
                        f"({', '.join([f'{r.target_table}({r.relation_type})' for r in relations[:3]])}"
                        + (f"..." if len(relations) > 3 else "") + ")"
                    )
                else:
                    log_process(
                        "REACT", "ANALYZE",
                        f"[{idx}/{len(nodes)}] 노드 분석 완료: 관계 없음"
                    )
                
                for rel in relations:
                    self.state.add_relation(rel)
                self.state.processed_count += 1
                
                if idx % 10 == 0 or idx == len(nodes):
                    progress = int(self.state.get_progress() * 100)
                    yield emit_message(f"      진행률: {progress}% ({idx}/{len(nodes)})")
                    
            except Exception as e:
                log_process(
                    "REACT", "ERROR",
                    f"[{idx}/{len(nodes)}] 노드 분석 실패: {node.node_id} - {e}",
                    logging.ERROR,
                    e
                )
                logger.warning(f"노드 분석 실패: {node.node_id} - {e}")
                self.state.processed_count += 1
        
        log_process(
            "REACT", "ANALYZE",
            f"테이블 관계 분석 완료: 총 {len(self.state.identified_relations)}개 관계 식별"
        )
        yield emit_message(f"   ✅ 테이블 관계 {len(self.state.identified_relations)}개 식별")
        
        # Step 3: Cypher 생성
        self.state.phase = ReactPhase.GENERATING
        log_process(
            "REACT", "GENERATE",
            f"Cypher 쿼리 생성 시작: {len(self.state.identified_relations)}개 관계"
        )
        yield emit_message("   📝 Cypher 쿼리 생성 중...")
        
        cypher_data = self._prepare_cypher_data()
        
        # 관계 유형별 통계
        rel_type_counts = {}
        for d in cypher_data:
            rel_type = d["relation_type"]
            rel_type_counts[rel_type] = rel_type_counts.get(rel_type, 0) + 1
        
        log_process(
            "REACT", "GENERATE",
            f"Cypher 데이터 준비 완료: 총 {len(cypher_data)}개 "
            f"(중복 제거 전: {len(self.state.identified_relations)}개, "
            f"제거: {len(self.state.identified_relations) - len(cypher_data)}개)"
        )
        if rel_type_counts:
            type_summary = ", ".join([f"{k}: {v}개" for k, v in rel_type_counts.items()])
            log_process("REACT", "GENERATE", f"관계 유형별 통계: {type_summary}")
        
        yield emit_message(f"   ✅ 테이블 참조 {len(cypher_data)}개 준비 완료")
        
        # Step 4: Cypher 실행 (UNWIND 배치)
        if cypher_data:
            self.state.phase = ReactPhase.EXECUTING
            log_process("REACT", "EXECUTE", f"Neo4j 저장 시작: {len(cypher_data)}개 관계")
            yield emit_message("   🚀 Neo4j 저장 중...")
            
            async for result in self._execute_batch_cypher(cypher_data):
                yield result
            
            log_process(
                "REACT", "EXECUTE",
                f"Neo4j 저장 완료: 총 {self.state.executed_count}개 관계 저장됨"
            )
            yield emit_message(f"   ✅ 테이블 관계 저장 완료")
        else:
            log_process("REACT", "EXECUTE", "저장할 관계 없음 → 스킵")
        
        self.state.phase = ReactPhase.COMPLETED
        log_process("REACT", "COMPLETE", "React Framework 완료")
        yield emit_message("   ✅ React Framework 완료")
    
    async def _analyze_node(self, node: DbSuspectNode) -> List[TableRelation]:
        """단일 노드에서 테이블 관계 분석 (LLM 기반 ReAct 패턴)
        
        Args:
            node: DB 의심노드
            
        Returns:
            식별된 테이블 관계 목록
        """
        from analyzer.react.llm_agent import ReactAgent
        from analyzer.react.state import ReactSessionState
        from analyzer.react.tools.context import ToolContext
        
        log_process(
            "REACT", "ANALYZE",
            f"LLM 기반 분석 시작: {node.file_name} (라인 {node.start_line}~{node.end_line})"
        )
        
        # ReactSessionState 생성
        state = ReactSessionState.new(
            db_suspect_node=node,
            remaining_tool_calls=15,
        )
        
        # ToolContext 생성
        tool_context = ToolContext(
            neo4j_client=self.client,
            db_suspect_node=node,
            react_run_id=f"node_{node.node_id}",
        )
        
        # ReactAgent 실행
        agent = ReactAgent()
        try:
            outcome = await agent.run(
                state=state,
                tool_context=tool_context,
                max_iterations=15,
            )
            
            # 결과에서 관계 추출
            relations: List[TableRelation] = []
            if outcome.status == "completed" and outcome.final_result:
                final_result = outcome.final_result
                
                # 테이블 정보 업데이트
                if "tables" in final_result:
                    tables = [t.get("name", "") for t in final_result["tables"] if t.get("name")]
                    if tables:
                        self.store.update_tables(node.node_id, tables)
                
                # 관계 생성
                if "relationships" in final_result:
                    for rel_data in final_result["relationships"]:
                        # 관계 유형 결정
                        rel_type = rel_data.get("type", "REFERENCES")
                        if not rel_type:
                            # node_type 기반으로 결정
                            dml_type = extract_dml_type(node.summary)
                            rel_type = self._get_relation_type(dml_type)
                        
                        relations.append(TableRelation(
                            source_table=rel_data.get("source", node.file_name),
                            target_table=rel_data.get("target", ""),
                            relation_type=rel_type,
                            target_schema=rel_data.get("target_schema", node.schema or "public"),
                            confidence=0.9,  # LLM 검증을 거쳤으므로 높은 신뢰도
                            source_node_id=node.node_id,
                        ))
                
                log_process(
                    "REACT", "ANALYZE",
                    f"LLM 분석 완료: {len(relations)}개 관계 식별"
                )
            else:
                log_process(
                    "REACT", "ANALYZE",
                    f"LLM 분석 실패 또는 미완료: status={outcome.status}"
                )
                # 실패 시 기존 규칙 기반 추출로 폴백
                return await self._analyze_node_fallback(node)
        
        except Exception as e:
            log_process(
                "REACT", "ERROR",
                f"LLM 분석 중 오류: {e}",
                logging.ERROR,
                e
            )
            # 오류 시 기존 규칙 기반 추출로 폴백
            return await self._analyze_node_fallback(node)
        
        return relations
    
    async def _analyze_node_fallback(self, node: DbSuspectNode) -> List[TableRelation]:
        """규칙 기반 폴백 분석 (기존 로직)"""
        relations: List[TableRelation] = []
        
        # Summary에서 테이블명 추출
        tables = extract_tables_from_summary(node.summary)
        log_process(
            "REACT", "EXTRACT",
            f"테이블 추출 (폴백): {len(tables)}개"
        )
        
        # DML 타입 추출
        dml_type = extract_dml_type(node.summary)
        rel_type = self._get_relation_type(dml_type)
        
        # 이미 설정된 테이블 정보가 있으면 병합
        if node.tables:
            tables = list(set(tables + node.tables))
        
        # 노드의 기본 스키마
        default_schema = node.schema or "public"
        
        # 각 테이블에 대해 관계 생성
        for table in tables:
            resolved_schema = await self._resolve_table_schema(table, default_schema)
            confidence = 0.9 if table in (node.tables or []) else 0.7
            relations.append(TableRelation(
                source_table=node.file_name,
                target_table=table,
                relation_type=rel_type,
                target_schema=resolved_schema,
                confidence=confidence,
                source_node_id=node.node_id,
            ))
        
        # 노드의 테이블 정보 업데이트
        if tables:
            self.store.update_tables(node.node_id, tables)
        
        return relations
    
    async def _resolve_table_schema(self, table_name: str, default_schema: str) -> str:
        """테이블의 스키마를 추론 (가장 확실하고 빠른 방법)
        
        우선순위:
        1. Neo4j에서 이미 존재하는 테이블의 스키마 조회 (DDL에서 생성된 테이블 우선)
        2. 노드의 default_schema 사용
        
        Args:
            table_name: 테이블명
            default_schema: 기본 스키마 (노드에서 가져온 스키마)
            
        Returns:
            스키마명
        """
        try:
            # Neo4j에서 테이블 조회 (DDL에서 생성된 것 우선)
            query = """
                MATCH (t:Table {name: $table_name})
                WHERE t.schema IS NOT NULL
                RETURN t.schema AS schema, t.description_source AS source
                ORDER BY 
                    CASE WHEN t.description_source = 'ddl' THEN 0 ELSE 1 END
                LIMIT 1
            """
            result = await self.client.execute_with_params(query, {"table_name": table_name})
            
            if result and result[0].get("schema"):
                return result[0]["schema"]
        except Exception as e:
            logger.debug(f"테이블 스키마 조회 실패: {table_name} - {e}")
        
        # 조회 실패 시 기본 스키마 사용
        return default_schema
    
    def _get_relation_type(self, dml_type: str) -> str:
        """DML 타입에 따른 관계 유형 결정 (언어 중립적)"""
        read_types = {"SELECT", "FETCH"}
        write_types = {"INSERT", "UPDATE", "DELETE", "MERGE"}
        
        if dml_type in read_types:
            return "READS_FROM"
        elif dml_type in write_types:
            return "WRITES_TO"
        else:
            return "REFERENCES"
    
    def _prepare_cypher_data(self) -> List[Dict[str, Any]]:
        """Cypher 실행을 위한 데이터 준비
        
        Returns:
            [{source, target, relation_type, confidence, schema}, ...]
        """
        # 중복 제거 (source + target + relation_type 기준)
        seen = set()
        data = []
        
        for rel in self.state.identified_relations:
            key = (rel.source_table, rel.target_table, rel.relation_type)
            if key not in seen:
                seen.add(key)
                data.append({
                    "source": rel.source_table,
                    "target": rel.target_table,
                    "relation_type": rel.relation_type,
                    "confidence": rel.confidence,
                    "source_column": rel.source_column or "",
                    "target_column": rel.target_column or "",
                    "schema": rel.target_schema or "public",  # 스키마 정보 포함
                })
        
        return data
    
    async def _execute_batch_cypher(
        self,
        data: List[Dict[str, Any]],
    ) -> AsyncGenerator[bytes, None]:
        """UNWIND 배치로 Cypher 실행 (MERGE 사용)
        
        ⚠️ 중요: 테이블이 이미 존재하면 description은 보존하고,
        analyzer_description만 업데이트합니다.
        
        Args:
            data: 관계 데이터 목록
            
        Yields:
            진행 상황 메시지
        """
        if not data:
            return
        
        # 관계 유형별로 그룹화
        reads_from = [d for d in data if d["relation_type"] == "READS_FROM"]
        writes_to = [d for d in data if d["relation_type"] == "WRITES_TO"]
        references = [d for d in data if d["relation_type"] == "REFERENCES"]
        
        log_process(
            "REACT", "EXECUTE",
            f"관계 유형별 그룹화: READS_FROM={len(reads_from)}개, "
            f"WRITES_TO={len(writes_to)}개, REFERENCES={len(references)}개"
        )
        
        total_count = 0
        
        # READS_FROM 관계 저장
        if reads_from:
            log_process("REACT", "EXECUTE", f"READS_FROM 관계 저장 시작: {len(reads_from)}개")
            query = """
                UNWIND $items AS item
                
                // 테이블 MERGE (이미 있으면 description 보존, 스키마 정보 사용)
                MERGE (t:Table {name: item.target, schema: item.schema})
                ON CREATE SET 
                    t.description = '',
                    t.description_source = '',
                    t.table_type = 'BASE TABLE',
                    t.db = 'unknown'
                // ON MATCH: description은 건드리지 않음
                
                // 소스 노드 찾기 (프로시저/함수/클래스 등)
                WITH t, item
                OPTIONAL MATCH (src)
                WHERE src.file_name = item.source
                   OR src.procedure_name = item.source
                   OR src.class_name = item.source
                
                // 관계 MERGE
                WITH t, src, item
                WHERE src IS NOT NULL
                MERGE (src)-[r:READS_FROM]->(t)
                SET r.confidence = item.confidence,
                    r.source = 'react'
                
                RETURN count(r) AS created
            """
            
            try:
                async with self._lock:
                    result = await self.client.execute_with_params(query, {"items": reads_from})
                count = result[0]["created"] if result else 0
                total_count += count
                log_process(
                    "REACT", "EXECUTE",
                    f"READS_FROM 관계 저장 완료: {count}개 (요청: {len(reads_from)}개)"
                )
                yield emit_message(f"      READS_FROM: {count}개")
            except Exception as e:
                log_process(
                    "REACT", "ERROR",
                    f"READS_FROM 저장 실패: {e}",
                    logging.ERROR,
                    e
                )
                logger.error(f"READS_FROM 저장 실패: {e}")
        
        # WRITES_TO 관계 저장
        if writes_to:
            log_process("REACT", "EXECUTE", f"WRITES_TO 관계 저장 시작: {len(writes_to)}개")
            query = """
                UNWIND $items AS item
                
                // 테이블 MERGE (이미 있으면 description 보존, 스키마 정보 사용)
                MERGE (t:Table {name: item.target, schema: item.schema})
                ON CREATE SET 
                    t.description = '',
                    t.description_source = '',
                    t.table_type = 'BASE TABLE',
                    t.db = 'unknown'
                
                // 소스 노드 찾기
                WITH t, item
                OPTIONAL MATCH (src)
                WHERE src.file_name = item.source
                   OR src.procedure_name = item.source
                   OR src.class_name = item.source
                
                // 관계 MERGE
                WITH t, src, item
                WHERE src IS NOT NULL
                MERGE (src)-[r:WRITES_TO]->(t)
                SET r.confidence = item.confidence,
                    r.source = 'react'
                
                RETURN count(r) AS created
            """
            
            try:
                async with self._lock:
                    result = await self.client.execute_with_params(query, {"items": writes_to})
                count = result[0]["created"] if result else 0
                total_count += count
                log_process(
                    "REACT", "EXECUTE",
                    f"WRITES_TO 관계 저장 완료: {count}개 (요청: {len(writes_to)}개)"
                )
                yield emit_message(f"      WRITES_TO: {count}개")
            except Exception as e:
                log_process(
                    "REACT", "ERROR",
                    f"WRITES_TO 저장 실패: {e}",
                    logging.ERROR,
                    e
                )
                logger.error(f"WRITES_TO 저장 실패: {e}")
        
        # REFERENCES 관계 저장
        if references:
            log_process("REACT", "EXECUTE", f"REFERENCES 관계 저장 시작: {len(references)}개")
            query = """
                UNWIND $items AS item
                
                // 테이블 MERGE (이미 있으면 description 보존, 스키마 정보 사용)
                MERGE (t:Table {name: item.target, schema: item.schema})
                ON CREATE SET 
                    t.description = '',
                    t.description_source = '',
                    t.table_type = 'BASE TABLE',
                    t.db = 'unknown'
                
                // 소스 노드 찾기
                WITH t, item
                OPTIONAL MATCH (src)
                WHERE src.file_name = item.source
                   OR src.procedure_name = item.source
                   OR src.class_name = item.source
                
                // 관계 MERGE
                WITH t, src, item
                WHERE src IS NOT NULL
                MERGE (src)-[r:REFERENCES]->(t)
                SET r.confidence = item.confidence,
                    r.source = 'react'
                
                RETURN count(r) AS created
            """
            
            try:
                async with self._lock:
                    result = await self.client.execute_with_params(query, {"items": references})
                count = result[0]["created"] if result else 0
                total_count += count
                log_process(
                    "REACT", "EXECUTE",
                    f"REFERENCES 관계 저장 완료: {count}개 (요청: {len(references)}개)"
                )
                yield emit_message(f"      REFERENCES: {count}개")
            except Exception as e:
                log_process(
                    "REACT", "ERROR",
                    f"REFERENCES 저장 실패: {e}",
                    logging.ERROR,
                    e
                )
                logger.error(f"REFERENCES 저장 실패: {e}")
        
        self.state.executed_count = total_count
        log_process(
            "REACT", "EXECUTE",
            f"전체 관계 저장 완료: 총 {total_count}개 (READS_FROM + WRITES_TO + REFERENCES)"
        )
    
    async def update_table_analyzer_description(
        self,
        table_name: str,
        analyzer_description: str,
        schema: Optional[str] = None,
    ) -> bool:
        """테이블의 analyzer_description만 업데이트 (description 보존)
        
        ⚠️ DDL에서 설정된 description은 건드리지 않음
        
        Args:
            table_name: 테이블명
            analyzer_description: AI 분석 설명
            schema: 스키마명 (선택)
            
        Returns:
            업데이트 성공 여부
        """
        params = {
            "table_name": table_name,
            "analyzer_description": escape_for_cypher(analyzer_description),
        }
        
        schema_filter = ""
        if schema:
            schema_filter = "AND t.schema = $schema"
            params["schema"] = schema
        
        query = f"""
            MATCH (t:Table)
            WHERE t.name = $table_name {schema_filter}
            SET t.analyzer_description = $analyzer_description
            RETURN t.name AS name
        """
        
        try:
            async with self._lock:
                result = await self.client.execute_with_params(query, params)
            return bool(result)
        except Exception as e:
            logger.error(f"analyzer_description 업데이트 실패: {e}")
            return False
    
    def get_state(self) -> Dict[str, Any]:
        """현재 상태 조회"""
        return self.state.to_dict()
