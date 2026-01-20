"""통합 코드 분석기 - DBMS/Framework 공통 처리

AST 기반 코드 분석 → Neo4j 그래프 생성.
dbms/framework 구분 없이 동일한 파이프라인으로 처리합니다.

분석 흐름:
1. [Phase 0] DDL 처리 (정적 파서)
2. [Phase 1] AST 그래프 생성 (병렬)
3. [Phase 2] LLM 분석 (병렬) + DB 의심노드 수집 + 비정형 문서 처리
4. [Phase 3] React Framework (DB 의심노드 → 테이블 관계 Cypher)
5. [Phase 4] 벡터라이징 (임베딩 생성)
6. [Phase 5] 리니지 분석 (ETL 패턴 감지)
7. [Phase 6] User Story 문서 생성 (BaseStreamingAnalyzer 공통)
"""

import asyncio
import json
import logging
import os
from typing import Any, AsyncGenerator, Optional, List, Dict, Tuple

import aiofiles

from clients.neo4j_client import Neo4jClient
from analyzer.core.base_analyzer import BaseStreamingAnalyzer, AnalysisStats
from analyzer.core.file_context import FileStatus, FileAnalysisContext
from analyzer.pipeline_control import pipeline_controller, PipelinePhase
from config.settings import settings
from util.rule_loader import RuleLoader
from util.utility_tool import escape_for_cypher
from util.stream_utils import (
    emit_data,
    emit_message,
    emit_phase_event,
    format_graph_result,
)
from util.utility_tool import (
    escape_for_cypher,
    log_process,
    parse_table_identifier,
    generate_user_story_document,
    split_ddl_into_chunks,
    calculate_code_token,
)
from clients.embedding_client import EmbeddingClient
from util.ddl_parser import parse_ddl as regex_parse_ddl
from store.db_suspect_store import db_suspect_store
from analyzer.react.agent import ReactAgent


class UnifiedAnalyzer(BaseStreamingAnalyzer):
    """통합 코드 분석기

    dbms/framework 구분 없이 동일한 파이프라인으로 처리합니다.
    
    파이프라인 단계:
    - Phase 0: DDL 처리 (정적 파서)
    - Phase 1: AST 그래프 생성 (병렬)
    - Phase 2: LLM 분석 (병렬) + DB 의심노드 수집
    - Phase 3: React Framework (DB 의심노드 → 테이블 관계 생성)
    - Phase 4: 벡터라이징 (임베딩 생성)
    - Phase 5: 리니지 분석 (ETL 패턴 감지)
    - Phase 6: User Story 문서 생성
    """

    # =========================================================================
    # 전략 메타데이터 (BaseStreamingAnalyzer 구현)
    # =========================================================================
    
    @property
    def strategy_name(self) -> str:
        return "통합"
    
    @property
    def strategy_emoji(self) -> str:
        return "🔍"
    
    @property
    def file_type_description(self) -> str:
        return "코드 파일"

    def __init__(self):
        self._cypher_lock = asyncio.Lock()
        self._file_semaphore: Optional[asyncio.Semaphore] = None
        self._ddl_schemas: set[str] = set()
        self._ddl_table_metadata: Dict[Tuple[str, str], Dict[str, Any]] = {}

    # =========================================================================
    # 메인 파이프라인 (BaseStreamingAnalyzer 구현)
    # =========================================================================

    async def run_pipeline(
        self,
        file_names: list[tuple[str, str]],
        client: Neo4jClient,
        config: Any,  # AnalysisConfig
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """통합 분석 파이프라인 실행

        흐름:
        1. DDL 처리 + 파일 로드 (병렬)
        2. Phase 1: AST 그래프 생성 (병렬)
        3. Phase 2: LLM 분석 (병렬) + DB 의심노드 수집
        4. Phase 3: React Framework (DB 의심노드 → 테이블 관계 생성)
        5. Phase 4: 벡터라이징 (임베딩 생성)
        6. Phase 5: 리니지 분석 (ETL 패턴 감지)

        Note: User Story Phase는 부모 클래스에서 처리
        
        Args:
            file_names: [(directory, json_filename), ...] AST JSON 파일 목록
            client: Neo4j 클라이언트
            config: 분석 설정 (AnalysisConfig)
            stats: 분석 통계
        """
        total_files = len(file_names)
        self._file_semaphore = asyncio.Semaphore(settings.concurrency.file_concurrency)

        # 파이프라인 상태 초기화
        pipeline_controller.reset()
        pipeline_state = pipeline_controller.get_state()

        # LLM 캐시 상태 표시
        if settings.llm.cache_enabled:
            cache_path = settings.llm.cache_db_path
            if not os.path.isabs(cache_path):
                cache_path = os.path.join(settings.path.base_dir, cache_path)
            cache_exists = os.path.exists(cache_path)
            cache_size = os.path.getsize(cache_path) if cache_exists else 0
            cache_size_str = (
                f"{cache_size / 1024:.1f}KB"
                if cache_size < 1024 * 1024
                else f"{cache_size / (1024 * 1024):.1f}MB"
            )
            yield emit_message(
                f"🗄️ LLM 캐시: 활성화 ({cache_size_str if cache_exists else '신규'})"
            )
        else:
            yield emit_message("🔄 LLM 캐시: 비활성화 (매번 새로운 LLM 호출)")

        if total_files > 0:
            yield emit_message(
                f"⚡ 병렬 처리: 파일 {settings.concurrency.file_concurrency}개 동시"
            )

        # ========== Phase 0: DDL 처리 ==========
        pipeline_state.set_phase(PipelinePhase.DDL_PROCESSING, "DDL 파일 처리 중", 0)
        yield emit_phase_event(0, "DDL 처리", "started", 0, {"canPause": True})

        async for chunk in self._run_ddl_phase(client, config, stats):
            yield chunk

        yield emit_phase_event(0, "DDL 처리", "completed", 100)

        # DDL 후 일시정지 체크
        if not await pipeline_state.wait_if_paused():
            yield emit_message("⏹️ 파이프라인이 중단되었습니다")
            pipeline_state.set_phase(PipelinePhase.CANCELLED)
            return

        # DDL만 있는 경우 (AST 파일 없음)
        if total_files == 0:
            yield emit_message("")
            yield emit_message("📋 DDL 파일만 처리되었습니다 (AST 파일 없음)")
            pipeline_state.set_phase(PipelinePhase.COMPLETED)
            return

        # ========== Phase 1: AST 그래프 생성 ==========
        pipeline_state.set_phase(PipelinePhase.AST_GENERATION, "AST 구조 그래프 생성 중", 0)
        yield emit_phase_event(1, "AST 구조 생성", "started", 0, {"canPause": True})

        yield emit_message("")
        yield self.emit_separator()
        yield self.emit_phase_header(1, "🏗️ AST 구조 그래프 생성", f"{total_files}개 AST 파일 병렬")
        yield self.emit_separator()

        contexts = await self._load_all_files(file_names, config)
        yield emit_message(f"   ✓ {len(contexts)}개 AST 파일 로드 완료")

        async for chunk in self._run_phase1(contexts, client, config, stats):
            yield chunk

        # Phase 1 결과 요약
        ph1_ok_count = sum(1 for c in contexts if c.status == FileStatus.PH1_OK)
        ph1_fail_count = sum(1 for c in contexts if c.status == FileStatus.PH1_FAIL)

        yield emit_message("")
        yield self.emit_phase_complete(1, f"{stats.static_nodes_created}개 노드 생성")
        yield emit_phase_event(
            1, "AST 구조 생성", "completed", 100, {"nodes": stats.static_nodes_created}
        )

        if ph1_fail_count > 0:
            yield self.emit_warning(
                f"Phase 1 실패: {ph1_fail_count}개 파일 → Phase 2 스킵 (토큰 절감)"
            )

        # Phase 1 후 일시정지 체크
        if not await pipeline_state.wait_if_paused():
            yield emit_message("⏹️ 파이프라인이 중단되었습니다")
            pipeline_state.set_phase(PipelinePhase.CANCELLED)
            return

        # ========== Phase 2: LLM 분석 ==========
        ph2_targets = [c for c in contexts if c.status == FileStatus.PH1_OK]

        pipeline_state.set_phase(PipelinePhase.LLM_ANALYSIS, "AI 분석 중", 0)
        yield emit_phase_event(
            2, "AI 분석", "started", 0, {"canPause": True, "files": len(ph2_targets)}
        )

        yield emit_message("")
        yield self.emit_separator()
        yield self.emit_phase_header(2, "🤖 AI 분석", f"{len(ph2_targets)}개 파일 병렬")
        yield self.emit_separator()

        if ph1_fail_count > 0:
            yield emit_message(
                f"   ℹ️ {ph1_fail_count}개 파일은 Phase 1 실패로 스킵됨 (토큰 절감)"
            )

        # LLM 분석 + DB 의심노드 수집
        async for chunk in self._run_phase2(ph2_targets, client, config, stats):
            yield chunk

        yield emit_message("")
        yield self.emit_phase_complete(2, f"{stats.llm_batches_executed}개 분석 완료")
        yield emit_phase_event(
            2, "AI 분석", "completed", 100, {"batches": stats.llm_batches_executed}
        )

        # Phase 2 후 일시정지 체크
        if not await pipeline_state.wait_if_paused():
            yield emit_message("⏹️ 파이프라인이 중단되었습니다")
            pipeline_state.set_phase(PipelinePhase.CANCELLED)
            return

        # ========== Phase 2-2: 비정형 문서 처리 (docs/ 폴더) ==========
        async for chunk in self._run_docs_phase(client, config, stats):
            yield chunk

        # ========== Phase 3: React Framework (DB 의심노드 → 테이블 관계) ==========
        pipeline_state.set_phase(
            PipelinePhase.REACT_FRAMEWORK, "React Framework 실행 중", 0
        )
        yield emit_phase_event(3, "React Framework", "started", 0, {"canPause": True})
        yield emit_message("")
        yield self.emit_separator()
        yield self.emit_phase_header(3, "🧠 React Framework", "DB 의심노드 분석")
        yield self.emit_separator()

        async for chunk in self._run_react_phase(client, config, stats):
            yield chunk

        yield emit_message("")
        yield self.emit_phase_complete(3, "React Framework 완료")
        yield emit_phase_event(3, "React Framework", "completed", 100)

        # Phase 3 후 일시정지 체크
        if not await pipeline_state.wait_if_paused():
            yield emit_message("⏹️ 파이프라인이 중단되었습니다")
            pipeline_state.set_phase(PipelinePhase.CANCELLED)
            return

        # ========== Phase 4: 벡터라이징 (임베딩 생성) ==========
        pipeline_state.set_phase(
            PipelinePhase.VECTORIZING, "테이블/컬럼 벡터라이징 중", 0
        )
        yield emit_phase_event(4, "벡터라이징", "started", 0, {"canPause": True})
        yield emit_message("")
        yield self.emit_separator()
        yield self.emit_phase_header(4, "🔢 벡터라이징", "임베딩 생성")
        yield self.emit_separator()

        async for chunk in self._run_vectorize_phase(client, config, stats):
            yield chunk

        yield emit_message("")
        yield self.emit_phase_complete(4, "벡터라이징 완료")
        yield emit_phase_event(
            4,
            "벡터라이징",
            "completed",
            100,
            {
                "tables_vectorized": stats.tables_vectorized,
                "columns_vectorized": stats.columns_vectorized,
            },
        )

        # Phase 4 후 일시정지 체크
        if not await pipeline_state.wait_if_paused():
            yield emit_message("⏹️ 파이프라인이 중단되었습니다")
            pipeline_state.set_phase(PipelinePhase.CANCELLED)
            return

        # ========== Phase 5: 리니지 분석 (ETL 패턴 감지) ==========
        pipeline_state.set_phase(
            PipelinePhase.LINEAGE_ANALYSIS, "데이터 리니지 분석 중", 0
        )
        yield emit_phase_event(5, "리니지 분석", "started", 0, {"canPause": True})
        yield emit_message("")
        yield self.emit_separator()
        yield self.emit_phase_header(5, "🔗 데이터 리니지 분석", "ETL 패턴 감지")
        yield self.emit_separator()

        async for chunk in self._run_lineage_phase(client, config, stats):
            yield chunk

        yield emit_message("")
        yield self.emit_phase_complete(5, "리니지 분석 완료")
        yield emit_phase_event(
            5,
            "리니지 분석",
            "completed",
            100,
            {
                "etl_count": getattr(stats, "etl_count", 0),
                "data_flows": getattr(stats, "data_flows", 0),
            },
        )

        # Phase 5 후 일시정지 체크
        if not await pipeline_state.wait_if_paused():
            yield emit_message("⏹️ 파이프라인이 중단되었습니다")
            pipeline_state.set_phase(PipelinePhase.CANCELLED)
            return

    # =========================================================================
    # User Story 문서 생성 (BaseStreamingAnalyzer 구현)
    # =========================================================================

    async def build_user_story_doc(
        self,
        client: Neo4jClient,
        config: Any,
    ) -> Optional[str]:
        """분석된 프로시저/클래스에서 User Story 문서 생성"""
        # PROCEDURE/FUNCTION/CLASS/INTERFACE 모두 조회
        query = """
            MATCH (__cy_n__)
            WHERE (__cy_n__:PROCEDURE OR __cy_n__:FUNCTION OR __cy_n__:TRIGGER OR __cy_n__:CLASS OR __cy_n__:INTERFACE)
              AND __cy_n__.summary IS NOT NULL
            OPTIONAL MATCH (__cy_n__)-[:HAS_USER_STORY]->(__cy_us__:UserStory)
            OPTIONAL MATCH (__cy_us__)-[:HAS_AC]->(__cy_ac__:AcceptanceCriteria)
            WITH __cy_n__, __cy_us__, collect(DISTINCT {
                id: __cy_ac__.id,
                title: __cy_ac__.title,
                given: __cy_ac__.given,
                when: __cy_ac__.when,
                then: __cy_ac__.then
            }) AS acceptance_criteria
            WITH __cy_n__, collect(DISTINCT {
                id: __cy_us__.id,
                role: __cy_us__.role,
                goal: __cy_us__.goal,
                benefit: __cy_us__.benefit,
                acceptance_criteria: acceptance_criteria
            }) AS user_stories
            RETURN coalesce(__cy_n__.procedure_name, __cy_n__.class_name) AS name,
                   __cy_n__.summary AS summary,
                   user_stories AS user_stories,
                   labels(__cy_n__)[0] AS type
            ORDER BY __cy_n__.file_name, __cy_n__.startLine
        """

        async with self._cypher_lock:
            results = await client.execute_queries([query])

        if not results or not results[0]:
            log_process(
                "ANALYZE",
                "USER_STORY",
                "User Story 생성 스킵: 분석된 코드가 없습니다",
                logging.INFO,
            )
            return None

        filtered = [
            r
            for r in results[0]
            if r.get("summary")
            or (r.get("user_stories") and len(r["user_stories"]) > 0)
        ]

        if not filtered:
            return None

        log_process(
            "ANALYZE", "USER_STORY", f"User Story 생성 | 대상={len(filtered)}개"
        )
        return generate_user_story_document(
            results=filtered,
            source_name="ROBO",
            source_type="코드 분석",
        )

    # =========================================================================
    # DDL 처리
    # =========================================================================

    async def _run_ddl_phase(
        self,
        client: Neo4jClient,
        config: Any,
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """DDL 파일 처리 - 테이블/컬럼 스키마 생성"""
        ddl_files = self._list_ddl_files(config)

        if not ddl_files:
            yield self.emit_skip("DDL 파일 없음 → 스키마 처리 건너뜀")
            return

        ddl_count = len(ddl_files)
        yield emit_message("")
        yield self.emit_separator()
        yield self.emit_phase_header(0, "📋 DDL 스키마 수집", f"{ddl_count}개 DDL")
        yield self.emit_separator()

        ddl_dir = config.dirs["ddl"]

        for idx, ddl_file in enumerate(ddl_files, 1):
            yield emit_message("")
            yield self.emit_file_start(idx, ddl_count, ddl_file)

            file_base_progress = int(((idx - 1) / ddl_count) * 100)
            file_end_progress = int((idx / ddl_count) * 100)

            ddl_graph = None
            ddl_stats = {"tables": 0, "columns": 0, "fks": 0}

            async for item in self._process_ddl(
                ddl_path=os.path.join(ddl_dir, ddl_file),
                client=client,
                file_name=ddl_file,
                config=config,
                emit_progress=True,
                file_base_progress=file_base_progress,
                file_end_progress=file_end_progress,
            ):
                if isinstance(item, tuple):
                    ddl_graph, ddl_stats = item
                else:
                    yield item

            if ddl_stats["tables"]:
                yield emit_message(f"   ✓ Table 노드: {ddl_stats['tables']}개")
            if ddl_stats["columns"]:
                yield emit_message(f"   ✓ Column 노드: {ddl_stats['columns']}개")
            if ddl_stats["fks"]:
                yield emit_message(f"   ✓ FK 관계: {ddl_stats['fks']}개")

            yield emit_phase_event(0, "DDL 처리", "running", file_end_progress)

            stats.add_ddl_result(
                ddl_stats["tables"], ddl_stats["columns"], ddl_stats["fks"]
            )

            if ddl_graph and (
                ddl_graph.get("Nodes") or ddl_graph.get("Relationships")
            ):
                yield emit_data(
                    graph=ddl_graph,
                    line_number=0,
                    analysis_progress=0,
                    current_file=f"DDL-{ddl_file}",
                )

        yield emit_message("")
        yield emit_message("📊 DDL 처리 완료:")
        yield emit_message(f"   • 테이블: {stats.ddl_tables}개")
        yield emit_message(f"   • 컬럼: {stats.ddl_columns}개")
        yield emit_message(f"   • FK: {stats.ddl_fks}개")

    def _list_ddl_files(self, config: Any) -> list[str]:
        """DDL 파일 목록 조회"""
        ddl_dir = config.dirs.get("ddl", "")
        if not ddl_dir:
            log_process("ANALYZE", "DDL", "DDL 디렉토리 설정 없음 - DDL 처리 생략")
            return []
        if not os.path.isdir(ddl_dir):
            log_process(
                "ANALYZE", "DDL", f"DDL 디렉토리 없음: {ddl_dir} - DDL 처리 생략"
            )
            return []
        try:
            files = sorted(
                f
                for f in os.listdir(ddl_dir)
                if os.path.isfile(os.path.join(ddl_dir, f))
            )
            if not files:
                log_process(
                    "ANALYZE",
                    "DDL",
                    f"DDL 디렉토리에 파일 없음: {ddl_dir} - DDL 처리 생략",
                )
                return []
            log_process("ANALYZE", "DDL", f"DDL 파일 발견: {len(files)}개")
            return files
        except OSError as e:
            log_process("ANALYZE", "DDL", f"DDL 디렉토리 읽기 실패: {ddl_dir} - {e}")
            return []

    def _apply_name_case(self, name: str, name_case: str) -> str:
        """메타데이터 대소문자 변환 적용"""
        if not name:
            return name
        if name_case == "uppercase":
            return name.upper()
        elif name_case == "lowercase":
            return name.lower()
        return name

    async def _process_ddl(
        self,
        ddl_path: str,
        client: Neo4jClient,
        file_name: str,
        config: Any,
        emit_progress: bool = True,
        use_llm: bool = False,
        file_base_progress: int = 0,
        file_end_progress: int = 100,
    ) -> AsyncGenerator[bytes | tuple[dict, dict], None]:
        """DDL 파일 처리 및 테이블/컬럼 노드 생성 (스트리밍)"""
        import re

        ddl_stats = {"tables": 0, "columns": 0, "fks": 0}

        file_range = file_end_progress - file_base_progress
        parsing_end = file_base_progress + int(file_range * 0.5)
        saving_start = parsing_end
        saving_end = file_end_progress

        async with aiofiles.open(ddl_path, "r", encoding="utf-8") as f:
            ddl_content = await f.read()

        total_tokens = calculate_code_token(ddl_content)

        # 정규식 파서 사용 (기본값 - 빠름)
        if not use_llm:
            if emit_progress:
                yield emit_message(f"   ⚡ 정규식 파서 사용 (빠른 모드)")
                yield emit_phase_event(
                    phase_num=0,
                    phase_name="DDL 처리",
                    status="in_progress",
                    progress=file_base_progress + int(file_range * 0.1),
                    details={"mode": "regex", "tokens": total_tokens},
                )

            try:
                parsed = await asyncio.to_thread(regex_parse_ddl, ddl_content)
                all_parsed_results = parsed.get("analysis", [])

                table_count = len(all_parsed_results)
                if emit_progress:
                    table_names = [
                        t.get("table", {}).get("name", "?")
                        for t in all_parsed_results[:5]
                    ]
                    preview = ", ".join(table_names)
                    if table_count > 5:
                        preview += f" 외 {table_count - 5}개"

                    yield emit_message(
                        f"   ✅ 파싱 완료: {table_count}개 테이블 ({preview})"
                    )
                    yield emit_phase_event(
                        phase_num=0,
                        phase_name="DDL 처리",
                        status="in_progress",
                        progress=parsing_end,
                        details={"tables_parsed": table_count, "mode": "regex"},
                    )

            except Exception as e:
                if emit_progress:
                    yield emit_message(f"   ❌ 정규식 파싱 실패: {str(e)[:80]}")
                raise ValueError(f"DDL 정규식 파싱 실패: {e}")
        else:
            # LLM 파서는 현재 지원하지 않음 (정적 파서만 사용)
            raise ValueError("LLM 파서는 더 이상 지원되지 않습니다. 정적 파서를 사용하세요.")

        parsed = {"analysis": all_parsed_results}
        db_name = (config.target or "postgres").lower()
        name_case = getattr(config, "name_case", "original")

        # UNWIND 배치용 데이터 수집
        schemas_data = []
        tables_data = []
        columns_data = []
        fks_data = []

        seen_schemas = set()
        seen_tables = set()

        for table_info in parsed.get("analysis", []):
            table = table_info.get("table", {})
            columns = table_info.get("columns", [])
            foreign_keys = table_info.get("foreignKeys", [])
            primary_keys = [
                str(pk).strip().upper()
                for pk in (table_info.get("primaryKeys") or [])
                if pk
            ]

            schema_raw = (table.get("schema") or "").strip()
            table_name_raw = (table.get("name") or "").strip()
            comment = (table.get("comment") or "").strip()
            table_type = (table.get("table_type") or "BASE TABLE").strip().upper()

            qualified = (
                f"{schema_raw}.{table_name_raw}" if schema_raw else table_name_raw
            )
            parsed_schema, parsed_name, _ = parse_table_identifier(qualified)

            schema = self._apply_name_case(
                parsed_schema if parsed_schema else "public", name_case
            )
            parsed_name = self._apply_name_case(parsed_name, name_case)

            if schema and schema.lower() != "public":
                self._ddl_schemas.add(schema)

            schema_key = (db_name, schema)
            if schema_key not in seen_schemas:
                seen_schemas.add(schema_key)
                schemas_data.append({"db": db_name, "name": schema})

            table_key = (db_name, schema, parsed_name)
            if table_key not in seen_tables:
                seen_tables.add(table_key)
                tables_data.append(
                    {
                        "db": db_name,
                        "schema": schema,
                        "name": parsed_name,
                        "description": escape_for_cypher(comment),
                        "description_source": "ddl" if comment else "",
                        "table_type": table_type,
                    }
                )
                ddl_stats["tables"] += 1

            column_metadata = {}
            for col in columns:
                col_name_raw = (col.get("name") or "").strip()
                if not col_name_raw:
                    continue
                col_name = self._apply_name_case(col_name_raw, name_case)
                col_comment = (col.get("comment") or "").strip()
                column_metadata[col_name] = {
                    "description": col_comment,
                    "dtype": (col.get("dtype") or col.get("type") or "").strip(),
                    "nullable": col.get("nullable", True),
                }

            cache_key = (schema.lower(), parsed_name.lower())
            self._ddl_table_metadata[cache_key] = {
                "description": comment,
                "columns": column_metadata,
                "original_schema": schema,
                "original_name": parsed_name,
            }

            for col in columns:
                col_name_raw = (col.get("name") or "").strip()
                if not col_name_raw:
                    continue

                col_name = self._apply_name_case(col_name_raw, name_case)
                col_type = (col.get("dtype") or col.get("type") or "").strip()
                col_nullable = col.get("nullable", True)
                col_comment = (col.get("comment") or "").strip()
                fqn = ".".join(filter(None, [schema, parsed_name, col_name])).lower()

                col_data = {
                    "fqn": escape_for_cypher(fqn),
                    "name": escape_for_cypher(col_name),
                    "dtype": escape_for_cypher(col_type),
                    "description": escape_for_cypher(col_comment),
                    "description_source": "ddl" if col_comment else "",
                    "nullable": col_nullable,
                    "table_db": db_name,
                    "table_schema": schema,
                    "table_name": parsed_name,
                }
                if col_name_raw.upper() in primary_keys:
                    col_data["pk_constraint"] = f"{parsed_name}_pkey"

                columns_data.append(col_data)
                ddl_stats["columns"] += 1

            for fk in foreign_keys:
                src_col_raw = (fk.get("column") or "").strip()
                ref = (fk.get("ref") or "").strip()
                if not src_col_raw or not ref or "." not in ref:
                    continue

                ref_table_part, ref_col_raw = ref.rsplit(".", 1)
                ref_schema_parsed, ref_table_raw, _ = parse_table_identifier(
                    ref_table_part
                )
                ref_schema_final = self._apply_name_case(
                    ref_schema_parsed or schema, name_case
                )
                ref_table = self._apply_name_case(ref_table_raw, name_case)
                src_col = self._apply_name_case(src_col_raw, name_case)
                ref_col = self._apply_name_case(ref_col_raw, name_case)

                fks_data.append(
                    {
                        "from_db": db_name,
                        "from_schema": schema,
                        "from_table": parsed_name,
                        "from_column": escape_for_cypher(src_col),
                        "to_db": db_name,
                        "to_schema": ref_schema_final or "",
                        "to_table": ref_table or "",
                        "to_column": escape_for_cypher(ref_col),
                    }
                )
                ddl_stats["fks"] += 1

        # UNWIND 배치 실행
        if emit_progress:
            yield emit_message(
                f"   💾 UNWIND 배치 저장 시작: {ddl_stats['tables']}개 테이블, {ddl_stats['columns']}개 컬럼, {ddl_stats['fks']}개 FK"
            )

        all_nodes: dict = {}
        all_relationships: dict = {}

        # 스키마 노드 생성
        if schemas_data:
            if emit_progress:
                yield emit_message(
                    f"      📦 [1/6] 스키마 {len(schemas_data)}개 생성 중..."
                )
            schema_query = """
            UNWIND $items AS item
            MERGE (__cy_s__:Schema {db: item.db, name: item.name})
            RETURN __cy_s__
            """
            async with self._cypher_lock:
                result = await client.run_batch_unwind(schema_query, schemas_data)
            for node in result.get("Nodes", []):
                all_nodes[node.get("Node ID")] = node

        # 테이블 노드 생성
        if tables_data:
            if emit_progress:
                yield emit_message(
                    f"      📦 [2/6] 테이블 {len(tables_data)}개 생성 중..."
                )
            # ⚠️ MERGE 시 description 보존 로직:
            # - ON CREATE: DDL에서 설정된 description 사용
            # - ON MATCH: description이 비어있을 때만 업데이트 (기존값 보존)
            # - analyzer_description은 항상 별도 Phase에서 업데이트
            table_query = """
            UNWIND $items AS item
            MERGE (__cy_t__:Table {db: item.db, schema: item.schema, name: item.name})
            ON CREATE SET 
                __cy_t__.description = item.description,
                __cy_t__.description_source = item.description_source,
                __cy_t__.table_type = item.table_type,
                __cy_t__.analyzer_description = ''
            ON MATCH SET
                __cy_t__.description = CASE 
                    WHEN __cy_t__.description IS NULL OR __cy_t__.description = '' 
                    THEN item.description 
                    ELSE __cy_t__.description 
                END,
                __cy_t__.description_source = CASE 
                    WHEN __cy_t__.description_source IS NULL OR __cy_t__.description_source = '' 
                    THEN item.description_source 
                    ELSE __cy_t__.description_source 
                END,
                __cy_t__.table_type = CASE 
                    WHEN __cy_t__.table_type IS NULL 
                    THEN item.table_type 
                    ELSE __cy_t__.table_type 
                END
            RETURN __cy_t__
            """
            async with self._cypher_lock:
                result = await client.run_batch_unwind(table_query, tables_data)
            for node in result.get("Nodes", []):
                all_nodes[node.get("Node ID")] = node

        # 테이블-스키마 관계 생성
        if tables_data:
            if emit_progress:
                yield emit_message(
                    f"      📦 [3/6] 테이블-스키마 관계 {len(tables_data)}개 생성 중..."
                )
            belongs_query = """
            UNWIND $items AS item
            MATCH (__cy_t__:Table {db: item.db, schema: item.schema, name: item.name})
            MATCH (__cy_s__:Schema {db: item.db, name: item.schema})
            MERGE (__cy_t__)-[__cy_r__:BELONGS_TO]->(__cy_s__)
            RETURN __cy_t__, __cy_r__, __cy_s__
            """
            async with self._cypher_lock:
                result = await client.run_batch_unwind(belongs_query, tables_data)
            for node in result.get("Nodes", []):
                all_nodes[node.get("Node ID")] = node
            for rel in result.get("Relationships", []):
                all_relationships[rel.get("Relationship ID")] = rel

        # 컬럼 노드 생성
        if columns_data:
            if emit_progress:
                yield emit_message(
                    f"      📦 [4/6] 컬럼 {len(columns_data)}개 생성 중..."
                )
            # ⚠️ MERGE 시 description 보존 로직 (테이블과 동일)
            column_query = """
            UNWIND $items AS item
            MERGE (__cy_c__:Column {fqn: item.fqn})
            ON CREATE SET 
                __cy_c__.name = item.name,
                __cy_c__.dtype = item.dtype,
                __cy_c__.description = item.description,
                __cy_c__.description_source = item.description_source,
                __cy_c__.nullable = item.nullable,
                __cy_c__.pk_constraint = item.pk_constraint,
                __cy_c__.analyzer_description = ''
            ON MATCH SET
                __cy_c__.name = item.name,
                __cy_c__.dtype = CASE WHEN __cy_c__.dtype IS NULL OR __cy_c__.dtype = '' THEN item.dtype ELSE __cy_c__.dtype END,
                __cy_c__.description = CASE 
                    WHEN __cy_c__.description IS NULL OR __cy_c__.description = '' 
                    THEN item.description 
                    ELSE __cy_c__.description 
                END,
                __cy_c__.description_source = CASE 
                    WHEN __cy_c__.description_source IS NULL OR __cy_c__.description_source = '' 
                    THEN item.description_source 
                    ELSE __cy_c__.description_source 
                END,
                __cy_c__.nullable = item.nullable,
                __cy_c__.pk_constraint = CASE 
                    WHEN item.pk_constraint IS NOT NULL 
                    THEN item.pk_constraint 
                    ELSE __cy_c__.pk_constraint 
                END
            RETURN __cy_c__
            """
            async with self._cypher_lock:
                result = await client.run_batch_unwind(column_query, columns_data)
            for node in result.get("Nodes", []):
                all_nodes[node.get("Node ID")] = node

        # 테이블-컬럼 관계 생성
        if columns_data:
            if emit_progress:
                yield emit_message(
                    f"      📦 [5/6] 테이블-컬럼 관계 {len(columns_data)}개 생성 중..."
                )
            has_column_query = """
            UNWIND $items AS item
            MATCH (__cy_t__:Table {db: item.table_db, schema: item.table_schema, name: item.table_name})
            MATCH (__cy_c__:Column {fqn: item.fqn})
            MERGE (__cy_t__)-[__cy_r__:HAS_COLUMN]->(__cy_c__)
            RETURN __cy_t__, __cy_r__, __cy_c__
            """
            async with self._cypher_lock:
                result = await client.run_batch_unwind(has_column_query, columns_data)
            for node in result.get("Nodes", []):
                all_nodes[node.get("Node ID")] = node
            for rel in result.get("Relationships", []):
                all_relationships[rel.get("Relationship ID")] = rel

        # FK 관계 생성
        if fks_data:
            if emit_progress:
                yield emit_message(
                    f"      📦 [6/6] FK 관계 {len(fks_data)}개 생성 중..."
                )
            # FK 참조 테이블 MERGE (기본 속성만 설정, description은 비워둠)
            ref_tables_query = """
            UNWIND $items AS item
            MERGE (__cy_rt__:Table {db: item.to_db, schema: item.to_schema, name: item.to_table})
            ON CREATE SET 
                __cy_rt__.description = '',
                __cy_rt__.description_source = '',
                __cy_rt__.table_type = 'BASE TABLE',
                __cy_rt__.analyzer_description = ''
            RETURN __cy_rt__
            """
            async with self._cypher_lock:
                result = await client.run_batch_unwind(ref_tables_query, fks_data)
            for node in result.get("Nodes", []):
                all_nodes[node.get("Node ID")] = node

            fk_query = """
            UNWIND $items AS item
            MATCH (__cy_t__:Table {db: item.from_db, schema: item.from_schema, name: item.from_table})
            MATCH (__cy_rt__:Table {db: item.to_db, schema: item.to_schema, name: item.to_table})
            MERGE (__cy_t__)-[__cy_r__:FK_TO_TABLE {sourceColumn: item.from_column, targetColumn: item.to_column}]->(__cy_rt__)
            ON CREATE SET __cy_r__.type = 'many_to_one', __cy_r__.source = 'ddl'
            RETURN __cy_t__, __cy_r__, __cy_rt__
            """
            async with self._cypher_lock:
                result = await client.run_batch_unwind(fk_query, fks_data)
            for node in result.get("Nodes", []):
                all_nodes[node.get("Node ID")] = node
            for rel in result.get("Relationships", []):
                all_relationships[rel.get("Relationship ID")] = rel

        if emit_progress:
            yield emit_message(
                f"   ✅ UNWIND 배치 저장 완료: {len(all_nodes)}개 노드, {len(all_relationships)}개 관계"
            )

        result = {
            "Nodes": list(all_nodes.values()),
            "Relationships": list(all_relationships.values()),
        }

        log_process(
            "ANALYZE",
            "DDL",
            f"DDL 처리 완료: {file_name} (T:{ddl_stats['tables']}, C:{ddl_stats['columns']}, FK:{ddl_stats['fks']})",
        )

        yield (result, ddl_stats)

    # =========================================================================
    # 파일 로드 (analysis/ 폴더의 AST JSON만 읽음 - source/ 폴더 쿼리 안함)
    # =========================================================================

    async def _load_all_files(
        self,
        file_names: list[tuple[str, str]],
        config: Any,
    ) -> List[FileAnalysisContext]:
        """모든 AST JSON 파일을 병렬로 로드합니다.
        
        ⚠️ source/ 폴더는 직접 쿼리하지 않음
        AST JSON의 code 필드에서 코드를 추출합니다.
        """

        async def load_single(directory: str, json_file_name: str) -> FileAnalysisContext:
            ast_path = os.path.join(
                config.dirs["analysis"], directory, json_file_name
            ) if directory else os.path.join(config.dirs["analysis"], json_file_name)
            
            # 원본 소스 파일명 추출 (.json 제거)
            base_name = os.path.splitext(json_file_name)[0]
            original_file_name = f"{base_name}"  # 확장자는 AST에서 추출

            async with aiofiles.open(ast_path, "r", encoding="utf-8") as ast_file:
                ast_content = await ast_file.read()
                ast_data = json.loads(ast_content)
                
                # 원본 파일명이 AST에 있으면 사용
                if ast_data.get("fileName"):
                    original_file_name = ast_data["fileName"]
                
                return FileAnalysisContext(
                    directory=directory,
                    file_name=original_file_name,
                    ast_data=ast_data,
                    source_lines=[],  # 더 이상 사용 안 함 (각 노드의 code 필드 사용)
                )

        tasks = [load_single(d, f) for d, f in file_names]
        return await asyncio.gather(*tasks)

    # =========================================================================
    # Phase 1: AST 그래프 생성
    # =========================================================================

    async def _run_phase1(
        self,
        contexts: List[FileAnalysisContext],
        client: Neo4jClient,
        config: Any,
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """Phase 1: 모든 파일의 AST 그래프를 병렬로 생성합니다.
        
        ⚠️ 통합 AST 처리: 언어에 관계없이 동일한 처리 로직 사용
        AST JSON 구조에서 노드를 추출하여 Neo4j 그래프로 변환합니다.
        """
        from analyzer.core.ast_processor import UnifiedAstProcessor

        completed = 0
        total = len(contexts)
        results_queue: asyncio.Queue = asyncio.Queue()

        async def process_file(ctx: FileAnalysisContext):
            async with self._file_semaphore:
                try:
                    name_case = getattr(config, "name_case", "original")

                    # 통합 AST 프로세서 (언어 중립적)
                    default_schema = self._resolve_default_schema(ctx.directory, name_case)
                    processor = UnifiedAstProcessor(
                        ast_data=ctx.ast_data,
                        directory=ctx.directory,
                        file_name=ctx.file_name,
                        api_key=config.api_key,
                        locale=config.locale,
                        last_line=len(ctx.source_lines) if ctx.source_lines else 1,
                        default_schema=default_schema,
                        ddl_table_metadata=self._ddl_table_metadata,
                        name_case=name_case,
                        target=getattr(config, "target", ""),
                    )

                    ctx.processor = processor

                    # 정적 그래프 생성
                    queries = processor.build_static_graph_queries()

                    if queries:
                        all_nodes = {}
                        all_relationships = {}
                        async with self._cypher_lock:
                            async for batch_result in client.run_graph_query(queries):
                                for node in batch_result.get("Nodes", []):
                                    all_nodes[node["Node ID"]] = node
                                for rel in batch_result.get("Relationships", []):
                                    all_relationships[rel["Relationship ID"]] = rel

                        graph = {
                            "Nodes": list(all_nodes.values()),
                            "Relationships": list(all_relationships.values()),
                        }
                        node_count = len(graph.get("Nodes", []))
                        rel_count = len(graph.get("Relationships", []))

                        ctx.status = FileStatus.PH1_OK
                        await results_queue.put(
                            {
                                "type": "success",
                                "file": ctx.file_name,
                                "graph": graph,
                                "node_count": node_count,
                                "rel_count": rel_count,
                            }
                        )
                    else:
                        ctx.status = FileStatus.PH1_OK
                        await results_queue.put(
                            {
                                "type": "success",
                                "file": ctx.file_name,
                                "graph": {"Nodes": [], "Relationships": []},
                                "node_count": 0,
                                "rel_count": 0,
                            }
                        )

                except Exception as e:
                    log_process(
                        "ANALYZE",
                        "ERROR",
                        f"Phase 1 오류 ({ctx.file_name}): {e}",
                        logging.ERROR,
                        e,
                    )
                    ctx.status = FileStatus.PH1_FAIL
                    ctx.error_message = str(e)[:100]
                    await results_queue.put(
                        {
                            "type": "error",
                            "file": ctx.file_name,
                            "message": str(e),
                        }
                    )
                    raise

        # 모든 파일 병렬 처리 시작
        tasks = [asyncio.create_task(process_file(ctx)) for ctx in contexts]

        # 결과 수신 및 스트리밍
        while completed < total:
            result = await asyncio.wait_for(results_queue.get(), timeout=300.0)
            result_type = result.get("type", "")

            completed += 1
            stats.files_completed = completed

            phase1_progress = int(completed / total * 50)

            if result_type == "error":
                yield emit_message(
                    f"   ❌ [{completed}/{total}] {result['file']}: {result['message'][:50]}"
                )
                stats.mark_file_failed(result["file"], "Phase1 실패")
            else:
                stats.add_graph_result(result["graph"], is_static=True)

                yield emit_message(f"   ✓ [{completed}/{total}] {result['file']}")

                yield emit_data(
                    graph=result["graph"],
                    line_number=0,
                    analysis_progress=int(completed / total * 50),
                    current_file=result["file"],
                )

        await asyncio.gather(*tasks, return_exceptions=True)

    # =========================================================================
    # Phase 2: LLM 분석
    # =========================================================================

    async def _run_phase2(
        self,
        contexts: List[FileAnalysisContext],
        client: Neo4jClient,
        config: Any,
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """Phase 2: Phase1 성공 파일의 LLM 분석을 병렬로 실행합니다."""

        if not contexts:
            yield emit_message("   ℹ️ 분석 대상 파일 없음")
            return

        completed = 0
        total = len(contexts)
        results_queue: asyncio.Queue = asyncio.Queue()

        async def analyze_file(ctx: FileAnalysisContext):
            async with self._file_semaphore:
                try:
                    if not ctx.processor:
                        raise ValueError(
                            f"Phase 1에서 프로세서 초기화 실패: {ctx.file_name}"
                        )

                    # LLM 분석 실행
                    # ⚠️ DB 의심노드는 ast_processor 내부에서 db_suspect_store에 직접 저장됨
                    analysis_queries, failed_batch_count, failed_details = (
                        await ctx.processor.run_llm_analysis()
                    )
                    
                    # 최상위 노드 summary + User Story 생성 (청크 처리 포함)
                    summary, user_stories, summary_queries = (
                        await ctx.processor.generate_summary_and_user_story()
                    )
                    if summary_queries:
                        analysis_queries.extend(summary_queries)
                        if summary:
                            log_process(
                                "ANALYZE", "SUMMARY",
                                f"✅ {ctx.file_name}: 최상위 노드 summary 생성 완료"
                                + (f" (User Story {len(user_stories)}개)" if user_stories else "")
                            )

                    if analysis_queries:
                        all_nodes = {}
                        all_relationships = {}
                        async with self._cypher_lock:
                            async for batch_result in client.run_graph_query(
                                analysis_queries
                            ):
                                for node in batch_result.get("Nodes", []):
                                    all_nodes[node["Node ID"]] = node
                                for rel in batch_result.get("Relationships", []):
                                    all_relationships[rel["Relationship ID"]] = rel
                                await results_queue.put(
                                    {
                                        "type": "batch_progress",
                                        "file": ctx.file_name,
                                        "batch": batch_result.get("batch", 0),
                                        "total_batches": batch_result.get(
                                            "total_batches", 0
                                        ),
                                        "graph": {
                                            "Nodes": batch_result.get("Nodes", []),
                                            "Relationships": batch_result.get(
                                                "Relationships", []
                                            ),
                                        },
                                    }
                                )

                        graph = {
                            "Nodes": list(all_nodes.values()),
                            "Relationships": list(all_relationships.values()),
                        }
                        ctx.status = FileStatus.PH2_OK
                        await results_queue.put(
                            {
                                "type": "success",
                                "file": ctx.file_name,
                                "graph": graph,
                                "query_count": len(analysis_queries),
                                "failed_batches": failed_batch_count,
                                "failed_details": failed_details,
                            }
                        )
                    else:
                        ctx.status = FileStatus.PH2_OK
                        await results_queue.put(
                            {
                                "type": "success",
                                "file": ctx.file_name,
                                "graph": {"Nodes": [], "Relationships": []},
                                "query_count": 0,
                                "failed_batches": failed_batch_count,
                            }
                        )

                    if failed_batch_count > 0:
                        raise ValueError(
                            f"{ctx.file_name}: {failed_batch_count}개 배치 실패"
                        )

                except Exception as e:
                    log_process(
                        "ANALYZE",
                        "ERROR",
                        f"Phase 2 오류 ({ctx.file_name}): {e}",
                        logging.ERROR,
                        e,
                    )
                    ctx.status = FileStatus.PH2_FAIL
                    ctx.error_message = str(e)[:100]
                    await results_queue.put(
                        {
                            "type": "error",
                            "file": ctx.file_name,
                            "message": str(e),
                        }
                    )
                    raise

        # 모든 파일 병렬 처리 시작
        tasks = [asyncio.create_task(analyze_file(ctx)) for ctx in contexts]

        # 결과 수신 및 스트리밍
        while completed < total:
            result = await asyncio.wait_for(results_queue.get(), timeout=600.0)
            result_type = result.get("type", "")

            if result_type == "warning":
                yield emit_message(f"   ⚠️ {result['file']}: {result['message']}")
                continue

            if result_type == "batch_progress":
                batch = result.get("batch", 0)
                total_batches = result.get("total_batches", 0)
                graph = result.get("graph")
                yield emit_message(
                    f"      📦 {result['file']}: 배치 {batch}/{total_batches} 저장 완료"
                )
                if graph:
                    yield emit_data(graph=graph)
                continue

            completed += 1
            phase2_progress = 50 + int(completed / total * 50)

            if result_type == "error":
                yield emit_message(
                    f"   ❌ [{completed}/{total}] {result['file']}: {result['message'][:50]}"
                )
                stats.mark_file_failed(result["file"], "Phase2 실패")
            else:
                stats.llm_batches_executed += 1
                graph = result["graph"]
                stats.add_graph_result(graph, is_static=False)

                failed_batches = result.get("failed_batches", 0)
                fail_info = (
                    f" (배치 {failed_batches}개 실패)" if failed_batches > 0 else ""
                )

                yield emit_message(
                    f"   ✓ [{completed}/{total}] {result['file']} (쿼리 {result['query_count']}개){fail_info}"
                )

                yield emit_data(
                    graph=graph,
                    line_number=0,
                    analysis_progress=phase2_progress,
                    current_file=result["file"],
                )

        await asyncio.gather(*tasks, return_exceptions=True)

        # DB 의심노드 수집 결과 출력
        db_suspect_count = db_suspect_store.count()
        if db_suspect_count > 0:
            yield emit_message(
                f"   📋 DB 의심노드 수집 완료: {db_suspect_count}개"
            )

    # =========================================================================
    # Phase 2-2: 비정형 문서 처리 (docs/ 폴더)
    # =========================================================================

    async def _run_docs_phase(
        self,
        client: Neo4jClient,
        config: Any,
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """비정형 문서 처리: docs/ 폴더에서 문서를 청킹 → 벡터라이징 → 그래프 저장"""
        docs_dir = config.dirs.get("docs", "")

        if not docs_dir or not os.path.isdir(docs_dir):
            yield emit_message("   ℹ️ docs/ 폴더 없음 → 비정형 문서 처리 건너뜀")
            return

        # docs 파일 목록 조회
        doc_files = []
        for root, _, files in os.walk(docs_dir):
            for f in files:
                if f.endswith((".txt", ".md", ".csv", ".json")):
                    doc_files.append(os.path.join(root, f))

        if not doc_files:
            yield emit_message("   ℹ️ 처리할 비정형 문서가 없습니다")
            return

        yield emit_message("")
        yield self.emit_separator()
        yield self.emit_phase_header(
            0, "📄 비정형 문서 처리", f"{len(doc_files)}개 문서"
        )
        yield self.emit_separator()

        # TODO: 문서 청킹 및 벡터라이징 구현
        # 현재는 플레이스홀더로 메시지만 출력
        for idx, doc_path in enumerate(doc_files, 1):
            doc_name = os.path.basename(doc_path)
            yield emit_message(f"   📄 [{idx}/{len(doc_files)}] {doc_name}")

        yield emit_message(f"   ✅ 비정형 문서 처리 완료: {len(doc_files)}개 문서")

    # =========================================================================
    # Phase 4: 벡터라이징
    # =========================================================================

    async def _run_vectorize_phase(
        self,
        client: Neo4jClient,
        config: Any,
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """Phase 4: 테이블/컬럼 벡터라이징 (배치 최적화)"""
        from openai import AsyncOpenAI

        api_key = config.api_key or settings.openai_api_key
        if not api_key:
            yield emit_message("   ⚠️ OpenAI API 키가 없어 벡터라이징을 건너뜁니다")
            return

        openai_client = AsyncOpenAI(api_key=api_key)
        embedding_client = EmbeddingClient(openai_client)

        # 테이블 벡터라이징
        yield emit_message("   📊 [Phase 4-1] 테이블 벡터라이징 시작...")

        table_query = """
        MATCH (__cy_t__:Table)
        WHERE (__cy_t__.vector IS NULL OR size(__cy_t__.vector) = 0)
          AND (__cy_t__.description IS NOT NULL OR __cy_t__.analyzed_description IS NOT NULL)
        RETURN elementId(__cy_t__) AS tid,
               __cy_t__.name AS name,
               __cy_t__.schema AS schema,
               trim(
                 coalesce(__cy_t__.description, '') +
                 CASE WHEN __cy_t__.analyzed_description IS NOT NULL AND __cy_t__.analyzed_description <> ''
                      THEN ' | AI 분석: ' + __cy_t__.analyzed_description
                      ELSE ''
                 END
               ) AS description
        ORDER BY __cy_t__.schema, __cy_t__.name
        """

        try:
            async with self._cypher_lock:
                result = await client.execute_queries([table_query])

            tables = result[0] if result and result[0] else []
            total_tables = len(tables)

            if total_tables == 0:
                yield emit_message("      ℹ️ 벡터화할 테이블이 없습니다")
            else:
                yield emit_message(f"      📋 벡터화 대상: {total_tables}개 테이블")

                batch_size = 50
                for batch_idx in range(0, total_tables, batch_size):
                    batch = tables[batch_idx : batch_idx + batch_size]
                    batch_num = batch_idx // batch_size + 1
                    total_batches = (total_tables + batch_size - 1) // batch_size

                    valid_items = []
                    texts = []
                    for item in batch:
                        description = item.get("description", "") or ""
                        if not description:
                            continue
                        text = embedding_client.format_table_text(
                            table_name=item.get("name", ""), description=description
                        )
                        texts.append(text)
                        valid_items.append(item)

                    if not texts:
                        continue

                    yield emit_message(
                        f"      🔄 [{batch_num}/{total_batches}] 테이블 {len(valid_items)}개 임베딩 생성 중..."
                    )

                    vectors = await embedding_client.embed_batch(texts)

                    vector_updates = []
                    for item, vector in zip(valid_items, vectors):
                        if vector:
                            vector_updates.append(
                                {"tid": item["tid"], "vector": vector}
                            )
                            stats.tables_vectorized += 1

                    if vector_updates:
                        update_query = """
                        UNWIND $items AS item
                        MATCH (__cy_t__) WHERE elementId(__cy_t__) = item.tid
                        SET __cy_t__.vector = item.vector
                        RETURN __cy_t__
                        """
                        async with self._cypher_lock:
                            await client.execute_with_params(
                                update_query, {"items": vector_updates}
                            )

                        yield emit_message(
                            f"      ✓ [{batch_num}/{total_batches}] {len(vector_updates)}개 테이블 벡터 저장 완료"
                        )

                yield emit_message(
                    f"   ✅ 테이블 벡터라이징 완료: {stats.tables_vectorized}개 테이블"
                )

        except Exception as e:
            yield emit_message(f"   ⚠️ 테이블 벡터라이징 실패: {str(e)[:100]}")

        # 컬럼 벡터라이징
        yield emit_message("   📊 [Phase 4-2] 컬럼 벡터라이징 시작...")

        column_query = """
        MATCH (__cy_t__:Table)-[:HAS_COLUMN]->(__cy_c__:Column)
        WHERE (__cy_c__.vector IS NULL OR size(__cy_c__.vector) = 0)
          AND (__cy_c__.description IS NOT NULL OR __cy_c__.analyzed_description IS NOT NULL)
        RETURN elementId(__cy_c__) AS cid,
               __cy_c__.name AS column_name,
               __cy_t__.name AS table_name,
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

        try:
            async with self._cypher_lock:
                result = await client.execute_queries([column_query])

            columns = result[0] if result and result[0] else []
            total_columns = len(columns)

            if total_columns == 0:
                yield emit_message("      ℹ️ 벡터화할 컬럼이 없습니다")
            else:
                yield emit_message(f"      📋 벡터화 대상: {total_columns}개 컬럼")

                batch_size = 50
                for i in range(0, total_columns, batch_size):
                    batch = columns[i : i + batch_size]
                    batch_num = i // batch_size + 1
                    total_batches = (total_columns + batch_size - 1) // batch_size
                    texts = []

                    for item in batch:
                        text = embedding_client.format_column_text(
                            column_name=item.get("column_name", ""),
                            table_name=item.get("table_name", ""),
                            dtype=item.get("dtype", ""),
                            description=item.get("description", ""),
                        )
                        texts.append(text)

                    yield emit_message(
                        f"      🔄 [{batch_num}/{total_batches}] 컬럼 {len(texts)}개 임베딩 생성 중..."
                    )

                    vectors = await embedding_client.embed_batch(texts)

                    vector_updates = []
                    for item, vector in zip(batch, vectors):
                        if vector:
                            vector_updates.append({"cid": item["cid"], "vector": vector})
                            stats.columns_vectorized += 1

                    if vector_updates:
                        update_query = """
                        UNWIND $items AS item
                        MATCH (__cy_c__) WHERE elementId(__cy_c__) = item.cid
                        SET __cy_c__.vector = item.vector
                        RETURN __cy_c__
                        """
                        async with self._cypher_lock:
                            await client.execute_with_params(
                                update_query, {"items": vector_updates}
                            )

                        yield emit_message(
                            f"      ✓ [{batch_num}/{total_batches}] {len(vector_updates)}개 컬럼 벡터 저장 완료"
                        )

                yield emit_message(
                    f"   ✅ 컬럼 벡터라이징 완료: {stats.columns_vectorized}개 컬럼"
                )

        except Exception as e:
            yield emit_message(f"   ⚠️ 컬럼 벡터라이징 실패: {str(e)[:100]}")

    # =========================================================================
    # Phase 5: 리니지 분석
    # =========================================================================

    async def _run_lineage_phase(
        self,
        client: Neo4jClient,
        config: Any,
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """ETL 패턴 감지 및 데이터 리니지 관계 생성
        
        ⚠️ source/ 폴더는 직접 쿼리하지 않음
        Neo4j에 저장된 PROCEDURE/FUNCTION 노드에서 코드를 추출하여 분석
        """
        from analyzer.lineage_analyzer import LineageAnalyzer, LineageInfo

        # Neo4j에서 PROCEDURE/FUNCTION 노드의 코드 조회
        query = """
            MATCH (n)
            WHERE (n:PROCEDURE OR n:FUNCTION) AND n.code IS NOT NULL
            RETURN n.file_name AS file_name, n.code AS code, n.procedure_name AS name
        """
        
        try:
            results = await client.execute_queries([query])
            nodes = results[0] if results and results[0] else []
        except Exception as e:
            log_process("LINEAGE", "ERROR", f"프로시저 조회 실패: {e}")
            yield emit_message("   ⚠️ 프로시저 조회 실패 → 리니지 분석 건너뜀")
            return

        if not nodes:
            yield emit_message("   ℹ️ 분석된 프로시저 없음 → 리니지 분석 건너뜀")
            return

        yield emit_message(f"   🔍 {len(nodes)}개 프로시저에서 ETL 패턴 분석...")

        lineage_analyzer = LineageAnalyzer(dbms="oracle")
        all_lineages: list[LineageInfo] = []

        for node in nodes:
            file_name = node.get("file_name", "unknown")
            code = node.get("code", "")

            if not code:
                continue

            try:
                lineages = lineage_analyzer.analyze_sql_content(code, file_name)

                etl_lineages = [l for l in lineages if l.is_etl]
                if etl_lineages:
                    for l in etl_lineages:
                        l.file_name = file_name
                    all_lineages.extend(etl_lineages)
                    yield emit_message(
                        f"   ✅ {file_name}: ETL 패턴 {len(etl_lineages)}개 감지"
                    )

            except Exception as e:
                log_process("LINEAGE", "ERROR", f"{file_name} 분석 실패: {e}")

        if all_lineages:
            yield emit_message(
                f"\n   📊 총 {len(all_lineages)}개 ETL 패턴 → Neo4j 저장..."
            )

            try:
                name_case = getattr(config, "name_case", "original")

                result = await lineage_analyzer.save_lineage_to_neo4j(
                    client=client,
                    lineage_list=all_lineages,
                    file_name="",
                    name_case=name_case,
                )

                if not hasattr(stats, "etl_count"):
                    stats.etl_count = 0
                if not hasattr(stats, "data_flows"):
                    stats.data_flows = 0

                stats.etl_count = result.get("etl_nodes", 0)
                stats.data_flows = result.get("data_flows", 0)

                yield emit_message(
                    f"   ✅ 리니지 저장 완료: "
                    f"ETL 프로시저 {result.get('etl_nodes', 0)}개, "
                    f"ETL_READS {result.get('etl_reads', 0)}개, "
                    f"ETL_WRITES {result.get('etl_writes', 0)}개, "
                    f"DATA_FLOWS_TO {result.get('data_flows', 0)}개"
                )

            except Exception as e:
                yield emit_message(f"   ⚠️ 리니지 저장 실패: {str(e)[:100]}")
                log_process("LINEAGE", "ERROR", f"Neo4j 저장 실패: {e}")
        else:
            yield emit_message("   ℹ️ ETL 패턴 없음 → 리니지 관계 미생성")

    # =========================================================================
    # Phase 6: React Framework
    # =========================================================================

    async def _run_react_phase(
        self,
        client: Neo4jClient,
        config: Any,
        stats: AnalysisStats,
    ) -> AsyncGenerator[bytes, None]:
        """React Framework: DB 의심노드 기반 테이블 관계 Cypher 생성/실행
        
        흐름:
        1. DB 의심노드 수집 (DbSuspectStore에서)
        2. summary에서 테이블/컬럼 추출
        3. 관계 유형 결정 (READS_FROM, WRITES_TO, REFERENCES)
        4. Cypher 쿼리 생성 및 실행 (MERGE 사용)
        
        Note: 테이블 description은 보존되고, analyzer_description만 업데이트됨
        """
        db_suspect_count = db_suspect_store.count()
        
        if db_suspect_count == 0:
            yield emit_message("   ℹ️ DB 의심노드 없음 → React Framework 건너뜀")
            return

        yield emit_message(
            f"   🧠 DB 의심노드 {db_suspect_count}개 분석 시작..."
        )

        # React Agent 실행
        react_agent = ReactAgent(
            client=client,
            api_key=config.api_key,
            store=db_suspect_store,
        )
        
        async for chunk in react_agent.run():
            yield chunk
        
        # 통계 업데이트
        state = react_agent.get_state()
        if not hasattr(stats, "react_relations"):
            stats.react_relations = 0
        stats.react_relations = state.get("identified_relations", 0)
        
        # DB 의심노드 저장소 초기화 (다음 분석을 위해)
        cleared_count = db_suspect_store.clear()
        log_process("REACT", "CLEANUP", f"DB 의심노드 저장소 초기화: {cleared_count}개 삭제")

    # =========================================================================
    # 헬퍼 메서드
    # =========================================================================

    def _resolve_default_schema(self, directory: str, name_case: str = "original") -> str:
        """파일 경로에서 기본 스키마를 결정합니다."""
        if not directory:
            return self._apply_name_case("public", name_case)

        parts = directory.replace("\\", "/").split("/")
        parts = [p for p in parts if p]

        if not parts:
            return self._apply_name_case("public", name_case)

        if self._ddl_schemas:
            ddl_schemas_lower_map = {s.lower(): s for s in self._ddl_schemas}
            for folder in reversed(parts):
                matched = ddl_schemas_lower_map.get(folder.lower())
                if matched:
                    return matched

        return self._apply_name_case(parts[-1], name_case)

