"""통합 AST 처리기 - 언어 중립적

모든 언어(PL/SQL, Java, Kotlin 등)의 AST를 동일한 방식으로 처리합니다.

레거시 로직 완전 통합:
- StatementNode 기반 트리 구조
- completion_event/context_ready_event로 비동기 의존성 관리
- parent_context.yaml을 통한 부모 컨텍스트 LLM 생성
- get_compact_code()로 자식 summary 치환
- 부모/리프 노드 분리 배치 처리

AST 구조 요구사항:
- type: 노드 타입 (PROCEDURE, FUNCTION, CLASS, METHOD 등)
- name: 노드 이름
- startLine, endLine: 코드 범위
- code: 원본 코드 (선택)
- signature: 시그니처 (선택)
- modifiers: 수정자 (선택)
- returnType: 반환 타입 (선택)
- parameters: 파라미터 (선택)
- genericType: 제네릭 타입 (선택)
- extendsType: 상속 타입 (선택)
- implementsTypes: 구현 인터페이스 (선택)
- fieldType: 필드 타입 (선택)
- schema: 스키마 (선택)
- children: 자식 노드 (선택)
"""

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional, Tuple, Set

from config.settings import settings
from util.rule_loader import RuleLoader
from util.utility_tool import escape_for_cypher, log_process, calculate_code_token
from store.db_suspect_store import db_suspect_store
from analyzer.core.statement_node import StatementNode
from analyzer.core.batch import AnalysisBatch, BatchPlanner


logger = logging.getLogger(__name__)


class UnifiedAstProcessor:
    """통합 AST 처리기
    
    언어에 관계없이 동일한 AST 구조를 처리합니다.
    레거시 로직 완전 통합:
    - StatementNode 기반 트리 구조 (asyncio.Event 의존성 관리)
    - 부모 컨텍스트 LLM 생성 (parent_context.yaml)
    - 자식 완료 대기 후 부모 분석
    - get_compact_code()로 자식 summary 치환
    """
    
    # 최상위 노드 타입 (프로시저, 클래스 등)
    TOP_LEVEL_TYPES = {
        # DBMS
        "PROCEDURE", "FUNCTION", "TRIGGER", "PACKAGE", "PACKAGE_BODY",
        # Framework
        "CLASS", "INTERFACE", "ENUM", "ANNOTATION", "RECORD",
    }
    
    # DML 노드 타입
    DML_TYPES = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "FETCH"}
    
    # 분석 대상 노드 타입
    ANALYZABLE_TYPES = TOP_LEVEL_TYPES | DML_TYPES | {
        "METHOD", "CONSTRUCTOR", "FIELD", "IF", "LOOP", "FOR", "WHILE",
        "TRY", "CATCH", "EXCEPTION", "CASE", "WHEN", "CURSOR",
        "DECLARE", "EXECUTE_IMMEDIATE", "ASSIGNMENT",
    }
    
    # 컨텍스트 생성 제외 타입 (없음 - 모든 부모 노드가 컨텍스트 생성 대상)
    CONTEXT_EXCLUDED_TYPES: set = set()
    
    def __init__(
        self,
        ast_data: Dict[str, Any],
        directory: str = "",
        file_name: str = "",
        api_key: str = "",
        locale: str = "ko",
        last_line: int = 0,
        default_schema: str = "public",
        ddl_table_metadata: Optional[Dict] = None,
        name_case: str = "original",
        target: str = "",
    ):
        self.ast_data = ast_data
        self.directory = directory
        self.file_name = file_name
        self.api_key = api_key
        self.locale = locale
        self.last_line = last_line or 1
        self.default_schema = default_schema
        self.ddl_table_metadata = ddl_table_metadata or {}
        self.name_case = name_case
        
        # RuleLoader 인스턴스 (target_lang은 메타데이터용)
        self._rule_loader = RuleLoader(target_lang=target)
        
        # StatementNode 트리 구조
        self._nodes: List[StatementNode] = []
        self._top_level_node: Optional[StatementNode] = None
        self._node_map: Dict[int, StatementNode] = {}  # node_id -> StatementNode
        
        # 노드 추출 및 트리 구성
        self._extract_nodes_as_tree(ast_data)
    
    def _extract_nodes_as_tree(self, root: Dict[str, Any]) -> None:
        """AST에서 노드 추출 및 StatementNode 트리 구성"""
        self._node_id_counter = 0
        self._extract_recursive(root, parent_node=None)
        
        log_process(
            "ANALYZE", "COLLECT",
            f"노드 추출 완료: {self.file_name} ({len(self._nodes)}개 노드)"
        )
    
    def _extract_recursive(
        self,
        json_node: Dict[str, Any],
        parent_node: Optional[StatementNode],
    ) -> Optional[StatementNode]:
        """재귀적으로 AST 노드를 StatementNode로 변환"""
        if not json_node:
            return None
        
        node_type = json_node.get("type", "").upper()
        start_line = json_node.get("startLine", 1)
        end_line = json_node.get("endLine", self.last_line)
        
        # 분석 대상 노드만 StatementNode 생성
        if node_type not in self.ANALYZABLE_TYPES:
            # 자식은 부모에 연결
            for child in json_node.get("children", []):
                self._extract_recursive(child, parent_node)
            return None
        
        # name 속성 처리: JSON에 있으면 사용, 없으면 type[startLine] 형식으로 지정
        node_name = json_node.get("name")
        if not node_name:
            node_name = f"{node_type}[{start_line}]"
        
        # 코드 추출 - 각 노드의 code 필드 필수
        code = json_node.get("code", "")
        if not code:
            log_process(
                "ANALYZE", "WARNING",
                f"⚠️ {self.file_name}: {node_type}[{start_line}~{end_line}]에 code 속성이 없습니다. 스킵합니다.",
                logging.WARNING
            )
            return None  # code가 없으면 노드 생성 안 함
        
        # 코드 라인 정보 - code 필드에서 직접 파싱 (이미 라인 번호 형식: "14: SELECT...")
        lines = self._parse_lines_from_code(code, start_line, end_line)
        
        # 토큰 계산
        token = calculate_code_token(code)
        
        # 자식 노드 존재 여부 (JSON 레벨)
        json_children = json_node.get("children", [])
        has_analyzable_children = any(
            c.get("type", "").upper() in self.ANALYZABLE_TYPES
            for c in json_children
        ) if json_children else False
        
        # unit_key/unit_name/unit_kind 결정
        unit_key = None
        unit_name = None
        unit_kind = None
        
        if node_type in {"PROCEDURE", "FUNCTION", "TRIGGER", "PACKAGE", "PACKAGE_BODY"}:
            unit_key = f"{self.file_name}:{node_name}"
            unit_name = node_name
            unit_kind = node_type
        elif node_type in {"CLASS", "INTERFACE", "ENUM", "ANNOTATION", "RECORD"}:
            unit_key = f"{self.file_name}:{node_name}"
            unit_name = node_name
            unit_kind = node_type
        elif parent_node:
            # 부모의 unit 정보 상속
            unit_key = parent_node.unit_key
            unit_name = parent_node.unit_name
            unit_kind = parent_node.unit_kind
        
        # StatementNode 생성
        self._node_id_counter += 1
        stmt_node = StatementNode(
            node_id=self._node_id_counter,
            start_line=start_line,
            end_line=end_line,
            node_type=node_type,
            code=code,
            token=token,
            has_children=has_analyzable_children,
            analyzable=True,
            unit_key=unit_key,
            unit_name=unit_name,
            unit_kind=unit_kind,
            schema_name=json_node.get("schema", self.default_schema),
            dml=(node_type in self.DML_TYPES),
            lines=lines,
            parent=parent_node,
            raw_node=json_node,
        )
        
        # 부모-자식 관계 설정
        if parent_node:
            parent_node.children.append(stmt_node)
        
        # 노드 등록
        self._nodes.append(stmt_node)
        self._node_map[stmt_node.node_id] = stmt_node
        
        # 최상위 노드 저장
        if node_type in self.TOP_LEVEL_TYPES and self._top_level_node is None:
            self._top_level_node = stmt_node
        
        # 자식 노드 재귀 처리
        for child in json_children:
            self._extract_recursive(child, stmt_node)
        
        return stmt_node
    
    def _parse_lines_from_code(self, code: str, start_line: int, end_line: int) -> List[Tuple[int, str]]:
        """code 필드에서 라인 정보 파싱 (이미 라인 번호가 포함된 경우)
        
        AST JSON의 각 노드에 포함된 code 필드는 이미 라인 번호 형식:
        "14: SELECT COUNT(*)\n15:     INTO v_exists"
        
        이 형식을 파싱하여 [(14, "SELECT COUNT(*)"), (15, "    INTO v_exists")] 반환
        """
        if not code:
            return []
        
        lines = []
        for raw_line in code.split('\n'):
            raw_line = raw_line.rstrip('\r')
            
            # "14: SELECT..." 형식 파싱
            if ':' in raw_line:
                colon_idx = raw_line.index(':')
                line_no_str = raw_line[:colon_idx].strip()
                try:
                    line_no = int(line_no_str)
                    # 콜론 이후의 텍스트 (첫 번째 공백만 제거)
                    text = raw_line[colon_idx + 1:]
                    if text.startswith(' '):
                        text = text[1:]
                    lines.append((line_no, text))
                    continue
                except ValueError:
                    pass
            
            # 라인 번호 형식이 아니면 시작 라인으로 추가
            lines.append((start_line, raw_line))
        
        return lines
    
    def build_static_graph_queries(self) -> List[str]:
        """정적 그래프 생성 쿼리 빌드
        
        Returns:
            Cypher 쿼리 리스트
        """
        queries = []
        
        if not self._nodes:
            return queries
        
        # 최상위 노드 생성
        top_node = self._top_level_node or self._nodes[0]
        top_type = top_node.node_type
        
        # 노드 타입에 따른 라벨 결정
        label = top_type
        
        # 기본 속성
        props = {
            "file_name": escape_for_cypher(self.file_name),
            "directory": escape_for_cypher(self.directory),
            "startLine": top_node.start_line,
            "endLine": top_node.end_line,
        }
        
        # raw_node에서 추가 속성 추출
        raw = top_node.raw_node or {}
        
        # 타입별 추가 속성
        if top_type in {"PROCEDURE", "FUNCTION", "TRIGGER"}:
            props["procedure_name"] = escape_for_cypher(raw.get("name", top_node.unit_name or ""))
            props["schema"] = escape_for_cypher(top_node.schema_name or self.default_schema)
        elif top_type in {"CLASS", "INTERFACE", "ENUM"}:
            props["class_name"] = escape_for_cypher(raw.get("name", top_node.unit_name or ""))
            extends = raw.get("extendsType", "")
            implements = raw.get("implementsTypes", [])
            if extends:
                props["extends"] = escape_for_cypher(extends)
            if implements:
                props["implements"] = [escape_for_cypher(i) for i in implements]
        
        # 공통 속성
        sig = raw.get("signature", "")
        mods = raw.get("modifiers", [])
        ret = raw.get("returnType", "")
        
        if sig:
            props["signature"] = escape_for_cypher(sig)
        if mods:
            props["modifiers"] = mods
        if ret:
            props["returnType"] = escape_for_cypher(ret)
        
        # 최상위 노드 MERGE 쿼리
        props_str = ", ".join(f"n.{k} = {self._format_value(v)}" for k, v in props.items())
        query = f"""
            MERGE (n:{label} {{file_name: '{escape_for_cypher(self.file_name)}'}})
            SET {props_str}
            RETURN n
        """
        queries.append(query)
        
        # 하위 노드 생성 (DML, METHOD 등)
        for node in self._nodes:
            if node == top_node:
                continue
            
            child_type = node.node_type
            child_raw = node.raw_node or {}
            
            child_props = {
                "file_name": escape_for_cypher(self.file_name),
                "startLine": node.start_line,
                "endLine": node.end_line,
            }
            
            child_name = child_raw.get("name", "")
            if child_name:
                child_props["name"] = escape_for_cypher(child_name)
            
            child_label = child_type
            
            child_props_str = ", ".join(
                f"c.{k} = {self._format_value(v)}" for k, v in child_props.items()
            )
            
            # 자식 노드 생성 및 관계 연결
            child_query = f"""
                MATCH (p:{label} {{file_name: '{escape_for_cypher(self.file_name)}'}})
                MERGE (c:{child_label} {{
                    file_name: '{escape_for_cypher(self.file_name)}',
                    startLine: {node.start_line},
                    endLine: {node.end_line}
                }})
                SET {child_props_str}
                MERGE (p)-[:HAS_CHILD]->(c)
                RETURN c
            """
            queries.append(child_query)
        
        return queries
    
    def _format_value(self, value: Any) -> str:
        """Cypher 값 포맷팅"""
        if isinstance(value, str):
            return f"'{value}'"
        elif isinstance(value, bool):
            return "true" if value else "false"
        elif isinstance(value, (int, float)):
            return str(value)
        elif isinstance(value, list):
            items = ", ".join(self._format_value(v) for v in value)
            return f"[{items}]"
        else:
            return f"'{escape_for_cypher(str(value))}'"
    
    # =========================================================================
    # 레거시 통합: Phase 1.5 - 부모 컨텍스트 생성 (Top-down)
    # =========================================================================
    
    async def _generate_parent_contexts(self) -> None:
        """Top-down 순서로 부모 노드들의 컨텍스트 생성
        
        parent_context.yaml을 호출하여 스켈레톤 코드에서 핵심 컨텍스트 추출
        모든 부모 노드(PROCEDURE, CLASS 포함)가 컨텍스트 생성 대상
        """
        # 컨텍스트 생성 대상 노드 (자식이 있고 분석 가능한 모든 노드)
        parent_nodes = [
            n for n in self._nodes
            if n.needs_context_generation(self.CONTEXT_EXCLUDED_TYPES)
        ]
        
        if not parent_nodes:
            log_process("ANALYZE", "CONTEXT", "컨텍스트 생성 대상 노드 없음")
            return
        
        # 깊이 순 정렬 (얕은 것 먼저 - Top-down)
        parent_nodes.sort(key=lambda n: n.get_depth())
        
        log_process(
            "ANALYZE", "CONTEXT",
            f"부모 컨텍스트 생성 시작: {len(parent_nodes)}개 노드 (Top-down)"
        )
        
        for node in parent_nodes:
            try:
                # 부모의 컨텍스트 대기
                if node.parent:
                    await node.parent.context_ready_event.wait()
                
                # 스켈레톤 코드 생성
                skeleton = node.get_skeleton_code()
                
                # 조상 컨텍스트 수집
                ancestor_ctx = node.get_ancestor_context()
                
                # parent_context.yaml 호출
                context = await self._extract_parent_context(skeleton, ancestor_ctx)
                
                # 컨텍스트 저장 및 이벤트 설정
                node.context = context
                node.context_ready_event.set()
                
                log_process(
                    "ANALYZE", "CONTEXT",
                    f"부모 컨텍스트 생성 완료: {node.node_type}[{node.start_line}~{node.end_line}]"
                )
                
            except Exception as e:
                logger.error(f"부모 컨텍스트 생성 실패: {node.start_line}~{node.end_line} - {e}")
                node.context = ""
                node.context_ready_event.set()  # 실패해도 이벤트 설정
    
    async def _extract_parent_context(self, skeleton_code: str, ancestor_context: str) -> str:
        """parent_context.yaml을 통해 핵심 컨텍스트 추출"""
        try:
            result = await asyncio.to_thread(
                self._rule_loader.execute,
                "parent_context",
                {
                    "skeleton_code": skeleton_code,
                    "ancestor_context": ancestor_context,
                    "locale": self.locale,
                },
                self.api_key,
            )
            return result.get("context_summary", "").strip()
        except Exception as e:
            logger.error(f"parent_context LLM 호출 실패: {e}")
            return ""
    
    # =========================================================================
    # 레거시 통합: Phase 2 - LLM 분석 (자식 완료 대기)
    # =========================================================================
    
    async def run_llm_analysis(self) -> Tuple[List[str], int, List[Dict]]:
        """LLM 분석 실행 (레거시 로직 통합)
        
        처리 순서:
        1. Phase 1.5: 부모 컨텍스트 생성 (Top-down, parent_context.yaml)
        2. 배치 생성 (부모/리프 분리)
        3. 배치 병렬 처리 (completion_event 기반 의존성 보장)
        
        Returns:
            (queries, failed_batch_count, failed_details)
        """
        queries = []
        failed_count = 0
        failed_details = []
        
        if not self._nodes:
            return queries, failed_count, failed_details
        
        # 분석 대상 노드 필터링
        analyzable_nodes = [n for n in self._nodes if n.analyzable]
        
        if not analyzable_nodes:
            return queries, failed_count, failed_details
        
        log_process(
            "ANALYZE", "LLM",
            f"LLM 분석 시작: {self.file_name} ({len(analyzable_nodes)}개 노드)"
        )
        
        # Phase 1.5: 부모 컨텍스트 생성 (Top-down)
        await self._generate_parent_contexts()
        
        # 배치 생성 (부모/리프 분리)
        planner = BatchPlanner()
        batches = planner.plan(analyzable_nodes, include_dml_ranges=True)
        
        log_process(
            "ANALYZE", "BATCH",
            f"배치 생성 완료: {len(batches)}개 배치"
        )
        
        # 배치 병렬 처리 (세마포어로 동시 실행 제한)
        semaphore = asyncio.Semaphore(settings.concurrency.max_concurrency)
        
        async def process_batch_with_semaphore(batch: AnalysisBatch):
            async with semaphore:
                return await self._process_batch(batch)
        
        tasks = [process_batch_with_semaphore(batch) for batch in batches]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # 결과 취합
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                failed_count += 1
                failed_details.append({
                    "batch_id": batches[i].batch_id,
                    "error": str(result)[:100],
                })
            else:
                batch_queries, batch_failed = result
                queries.extend(batch_queries)
                if batch_failed:
                    failed_count += 1
                    failed_details.extend(batch_failed)
        
        return queries, failed_count, failed_details
    
    async def _process_batch(self, batch: AnalysisBatch) -> Tuple[List[str], List[Dict]]:
        """배치 처리 - 자식 완료 대기 후 실행
        
        레거시 로직 통합:
        - 부모 컨텍스트 대기 (context_ready_event)
        - 자식 완료 대기 (completion_event)
        - get_compact_code()로 자식 summary 치환
        """
        queries = []
        failed_details = []
        
        try:
            for node in batch.nodes:
                # 부모 컨텍스트 대기
                if node.parent:
                    await node.parent.context_ready_event.wait()
                
                # 자식 완료 대기 (부모 노드인 경우)
                if node.has_children:
                    for child in node.children:
                        await child.completion_event.wait()
                        if not child.ok:
                            node.ok = False  # 에러 전파
            
            # LLM 분석 실행
            code, context = batch.build_payload()  # get_compact_code() 호출
            
            # 분석 범위 준비
            ranges = [
                {
                    "startLine": n.start_line,
                    "endLine": n.end_line,
                    "type": n.node_type,
                    "name": n.raw_node.get("name", "") if n.raw_node else "",
                }
                for n in batch.nodes
            ]
            
            # LLM 호출
            result = await asyncio.to_thread(
                self._rule_loader.execute,
                "analysis",
                {
                    "code": code,
                    "ranges": json.dumps(ranges, ensure_ascii=False),
                    "count": len(ranges),
                    "context": context,
                    "locale": self.locale,
                },
                self.api_key,
            )
            
            # 결과 처리
            analysis_results = result.get("analysis", [])
            
            for node, analysis in zip(batch.nodes, analysis_results):
                summary = analysis.get("summary", "")
                calls = analysis.get("calls", [])
                is_db_related = analysis.get("is_db_related", False)
                
                # summary 저장 (자식이 부모의 get_compact_code에서 사용)
                node.summary = summary
                
                # summary 업데이트 쿼리
                node_type = node.node_type
                query = f"""
                    MATCH (n:{node_type} {{
                        file_name: '{escape_for_cypher(self.file_name)}',
                        startLine: {node.start_line},
                        endLine: {node.end_line}
                    }})
                    SET n.summary = '{escape_for_cypher(summary)}',
                        n.calls = {json.dumps(calls)},
                        n.is_db_related = {str(is_db_related).lower()}
                    RETURN n
                """
                queries.append(query)
                
                # DB 의심노드 저장 (메모리) - 스키마 정보 포함
                if is_db_related:
                    db_suspect_store.add_from_llm_result(
                        file_name=self.file_name,
                        start_line=node.start_line,
                        end_line=node.end_line,
                        summary=summary,
                        node_type=node.node_type,
                        code=node.code,
                        calls=calls,
                        schema=node.schema_name or self.default_schema,
                        directory=self.directory,
                    )
            
        except Exception as e:
            logger.error(f"배치 {batch.batch_id} 분석 실패: {e}")
            failed_details.append({
                "batch_id": batch.batch_id,
                "node_ranges": f"{batch.nodes[0].start_line}-{batch.nodes[-1].end_line}" if batch.nodes else "unknown",
                "error": str(e)[:100],
            })
            # 실패 시 ok 플래그 설정
            for node in batch.nodes:
                node.ok = False
        finally:
            # 완료 신호 (성공/실패 모두)
            for node in batch.nodes:
                node.completion_event.set()
        
        return queries, failed_details
    
    # =========================================================================
    # 레거시 통합: Unit Summary 처리 (청크 처리 + User Story 생성)
    # =========================================================================
    
    def _split_summaries_by_token(self, summaries: List[str], max_token: int) -> List[List[str]]:
        """토큰 기준으로 summaries 리스트를 청크로 분할합니다.
        
        레거시 로직과 동일하지만 리스트 기반으로 처리합니다.
        
        Args:
            summaries: summary 문자열 리스트
            max_token: 청크당 최대 토큰 수
            
        Returns:
            청크 리스트 (각 청크는 summary 문자열 리스트)
        """
        if not summaries:
            return []
        
        chunks = []
        current_chunk = []
        current_tokens = 0
        
        for summary in summaries:
            item_text = f"- {summary}"
            item_tokens = calculate_code_token(item_text)
            
            if current_tokens + item_tokens > max_token and current_chunk:
                chunks.append(current_chunk)
                current_chunk = []
                current_tokens = 0
            
            current_chunk.append(summary)
            current_tokens += item_tokens
        
        if current_chunk:
            chunks.append(current_chunk)
        
        return chunks
    
    async def generate_summary_and_user_story(self) -> Tuple[Optional[str], List[Dict[str, Any]], List[str]]:
        """최상위 노드 요약 생성 (청크 처리) + User Story 생성
        
        레거시 로직 통합:
        - 하위 summary를 청크로 분할
        - 각 청크를 병렬 처리
        - 청크 결과를 통합
        - 최종 summary로 User Story 생성
        
        Returns:
            (final_summary, user_stories, queries) 튜플
        """
        if not self._top_level_node:
            return None, [], []
        
        # 하위 노드들의 summary 수집
        child_summaries = []
        for node in self._nodes:
            if node != self._top_level_node and node.summary:
                child_summaries.append(node.summary)
        
        if not child_summaries:
            return None, [], []
        
        queries = []
        max_chunk_token = settings.batch.max_summary_chunk_token
        
        try:
            # 청크 분할
            chunks = self._split_summaries_by_token(child_summaries, max_chunk_token)
            
            if not chunks:
                return None, [], []
            
            # 청크가 1개면 로그 생략
            if len(chunks) > 1:
                log_process(
                    "ANALYZE", "SUMMARY",
                    f"📦 summary 청크 분할: {len(chunks)}개 청크 (토큰 한도: {max_chunk_token})"
                )
            
            # 청크별 병렬 처리
            async def process_chunk(chunk_idx: int, chunk: List[str]) -> str:
                chunk_text = "\n".join(f"- {s}" for s in chunk)
                chunk_tokens = calculate_code_token(chunk_text)
                
                if len(chunks) > 1:
                    log_process(
                        "ANALYZE", "SUMMARY",
                        f"  → 청크 {chunk_idx + 1}/{len(chunks)} 처리 시작 (토큰: {chunk_tokens})"
                    )
                
                result = await asyncio.to_thread(
                    self._rule_loader.execute,
                    "summary",
                    {
                        "summaries": chunk_text,
                        "locale": self.locale,
                    },
                    self.api_key,
                )
                return result.get("summary", "")
            
            chunk_results = await asyncio.gather(
                *[process_chunk(idx, chunk) for idx, chunk in enumerate(chunks)]
            )
            chunk_results = [r for r in chunk_results if r]
            
            if not chunk_results:
                logger.error("청크 처리 결과가 모두 비어있음")
                return None, [], []
            
            # 청크 통합
            if len(chunk_results) == 1:
                final_summary = chunk_results[0]
            else:
                # 여러 청크를 다시 통합
                combined_summaries = {f"CHUNK_{idx + 1}": s for idx, s in enumerate(chunk_results)}
                combined_text = "\n".join(f"- {k}: {v}" for k, v in combined_summaries.items())
                
                log_process("ANALYZE", "SUMMARY", f"📦 청크 통합 시작: {len(chunk_results)}개 청크")
                
                result = await asyncio.to_thread(
                    self._rule_loader.execute,
                    "summary",
                    {
                        "summaries": combined_text,
                        "locale": self.locale,
                    },
                    self.api_key,
                )
                final_summary = result.get("summary", "") or "\n\n".join(chunk_results)
            
            log_process("ANALYZE", "SUMMARY", "✅ summary 통합 완료")
            
            # 최상위 노드에 summary 저장
            self._top_level_node.summary = final_summary
            
            # User Story 생성
            user_stories = []
            if final_summary:
                try:
                    us_result = await asyncio.to_thread(
                        self._rule_loader.execute,
                        "user_story",
                        {
                            "summary": final_summary,
                            "locale": self.locale,
                        },
                        self.api_key,
                    )
                    user_stories = us_result.get("user_stories", []) or []
                    
                    if user_stories:
                        log_process("ANALYZE", "USER_STORY", f"✅ User Story 생성 완료: {len(user_stories)}개")
                    else:
                        log_process("ANALYZE", "USER_STORY", "✅ User Story 없음")
                except Exception as e:
                    logger.error(f"User Story 생성 실패: {e}")
            
            # Neo4j 쿼리 생성
            node_type = self._top_level_node.node_type
            summary_query = f"""
                MATCH (n:{node_type} {{
                    file_name: '{escape_for_cypher(self.file_name)}',
                    startLine: {self._top_level_node.start_line},
                    endLine: {self._top_level_node.end_line}
                }})
                SET n.summary = '{escape_for_cypher(final_summary)}'
                RETURN n
            """
            queries.append(summary_query)
            
            # User Story 노드 생성 쿼리
            if user_stories:
                for us_idx, us in enumerate(user_stories, 1):
                    us_id = us.get("id", f"US-{us_idx}")
                    role = escape_for_cypher(us.get("role", ""))
                    goal = escape_for_cypher(us.get("goal", ""))
                    benefit = escape_for_cypher(us.get("benefit", ""))
                    
                    # User Story 노드 생성 및 연결
                    us_query = f"""
                        MATCH (n:{node_type} {{
                            file_name: '{escape_for_cypher(self.file_name)}',
                            startLine: {self._top_level_node.start_line},
                            endLine: {self._top_level_node.end_line}
                        }})
                        MERGE (us:UserStory {{
                            id: '{us_id}',
                            file_name: '{escape_for_cypher(self.file_name)}'
                        }})
                        SET us.role = '{role}',
                            us.goal = '{goal}',
                            us.benefit = '{benefit}'
                        MERGE (n)-[:HAS_USER_STORY]->(us)
                        RETURN us
                    """
                    queries.append(us_query)
                    
                    # Acceptance Criteria 노드 생성
                    for ac_idx, ac in enumerate(us.get("acceptance_criteria", []), 1):
                        ac_id = ac.get("id", f"{us_id}-AC-{ac_idx}")
                        title = escape_for_cypher(ac.get("title", ""))
                        given = json.dumps(ac.get("given", []), ensure_ascii=False)
                        when_list = json.dumps(ac.get("when", []), ensure_ascii=False)
                        then_list = json.dumps(ac.get("then", []), ensure_ascii=False)
                        
                        ac_query = f"""
                            MATCH (us:UserStory {{
                                id: '{us_id}',
                                file_name: '{escape_for_cypher(self.file_name)}'
                            }})
                            MERGE (ac:AcceptanceCriteria {{
                                id: '{ac_id}',
                                file_name: '{escape_for_cypher(self.file_name)}'
                            }})
                            SET ac.title = '{title}',
                                ac.given = {given},
                                ac.when = {when_list},
                                ac.then = {then_list}
                            MERGE (us)-[:HAS_AC]->(ac)
                            RETURN ac
                        """
                        queries.append(ac_query)
            
            return final_summary, user_stories, queries
            
        except Exception as e:
            logger.error(f"요약/User Story 생성 실패: {e}")
            return None, [], []
    
    async def generate_summary(self) -> Optional[str]:
        """최상위 노드 요약 생성 (레거시 호환용 - generate_summary_and_user_story 사용 권장)
        
        Returns:
            생성된 요약 문자열
        """
        summary, _, _ = await self.generate_summary_and_user_story()
        return summary
    
    def get_unit_summary_store(self) -> Dict[str, List[str]]:
        """Unit별 summary 저장소 반환
        
        Returns:
            {unit_key: [summaries...]} 형태의 딕셔너리
        """
        store: Dict[str, List[str]] = {}
        
        for node in self._nodes:
            if node.summary and node.unit_key:
                if node.unit_key not in store:
                    store[node.unit_key] = []
                store[node.unit_key].append(node.summary)
        
        return store
