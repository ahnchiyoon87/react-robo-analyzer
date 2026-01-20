# 분석 파이프라인 상세 문서

## 목차
1. [전체 개요](#전체-개요)
2. [Phase 0: DDL 처리](#phase-0-ddl-처리)
3. [Phase 1: AST 그래프 생성](#phase-1-ast-그래프-생성)
4. [Phase 2: LLM 분석](#phase-2-llm-분석)
5. [Phase 2-2: 비정형 문서 처리](#phase-2-2-비정형-문서-처리)
6. [Phase 3: 테이블/컬럼 설명 보강](#phase-3-테이블컬럼-설명-보강)
7. [Phase 4: 벡터라이징](#phase-4-벡터라이징)
8. [Phase 5: 리니지 분석](#phase-5-리니지-분석)
9. [Phase 6: React Framework](#phase-6-react-framework)
10. [Phase 7: User Story 문서 생성](#phase-7-user-story-문서-생성)
11. [병렬 처리 vs 순차 처리](#병렬-처리-vs-순차-처리)
12. [노드 속성 처리 상세](#노드-속성-처리-상세)
13. [큰 노드 vs 작은 노드 처리](#큰-노드-vs-작은-노드-처리)
14. [데이터 흐름 다이어그램](#데이터-흐름-다이어그램)

---

## 전체 개요

### 입력 소스
⚠️ **중요**: `source/` 폴더는 직접 쿼리하지 않습니다.

- **`analysis/`**: AST JSON 파일 (파서가 생성한 결과)
- **`ddl/`**: DDL 파일 (정적 파서로 처리)
- **`docs/`**: 비정형 문서 (마크다운, 텍스트 등)

### 파이프라인 단계

```
[Phase 0] DDL 처리 (정적 파서)
    ↓
[Phase 1] AST 그래프 생성 (병렬) ← 모든 AST 파일 동시 처리
    ↓
[Phase 2] LLM 분석 (병렬) + DB 의심노드 수집 ← Phase 1 성공 파일만
    ↓
[Phase 2-2] 비정형 문서 처리 (병렬) ← docs/ 폴더
    ↓
[Phase 3] 테이블/컬럼 설명 보강 (순차)
    ↓
[Phase 4] 벡터라이징 (배치) ← 테이블/컬럼 임베딩 생성
    ↓
[Phase 5] 리니지 분석 (순차) ← ETL 패턴 감지
    ↓
[Phase 6] React Framework (순차) ← DB 의심노드 → 테이블 관계
    ↓
[Phase 7] User Story 문서 생성 (순차)
```

---

## Phase 0: DDL 처리

### 목적
DDL 파일을 정적 파서로 분석하여 테이블/컬럼 스키마를 Neo4j에 저장합니다.

### 처리 방식
- **순차 처리**: DDL 파일을 하나씩 순차적으로 처리
- **정적 파서**: 정규식 기반 파서 사용 (LLM 사용 안 함)

### 상세 흐름

#### 1. DDL 파일 탐색
```python
# unified_analyzer.py:488-516
def _list_ddl_files(self, config: Any) -> list[str]:
    ddl_dir = config.dirs.get("ddl", "")
    # ddl/ 폴더에서 모든 파일 목록 조회
    files = sorted(f for f in os.listdir(ddl_dir) if os.path.isfile(...))
    return files
```

#### 2. DDL 파일 파싱
```python
# unified_analyzer.py:528-597
async def _process_ddl(...):
    # 1. 파일 읽기
    async with aiofiles.open(ddl_path, "r", encoding="utf-8") as f:
        ddl_content = await f.read()
    
    # 2. 정규식 파서로 파싱
    parsed = await asyncio.to_thread(regex_parse_ddl, ddl_content)
    all_parsed_results = parsed.get("analysis", [])
    
    # 결과 구조:
    # {
    #   "analysis": [
    #     {
    #       "table": {"name": "users", "schema": "public", "comment": "사용자 테이블"},
    #       "columns": [
    #         {"name": "id", "dtype": "INTEGER", "nullable": False, "comment": "ID"},
    #         {"name": "name", "dtype": "VARCHAR(100)", "nullable": True, "comment": "이름"}
    #       ],
    #       "primaryKeys": ["id"],
    #       "foreignKeys": [
    #         {"column": "dept_id", "ref": "departments.id"}
    #       ]
    #     }
    #   ]
    # }
```

#### 3. 데이터 준비 (UNWIND 배치용)
```python
# unified_analyzer.py:603-738
# 1. 스키마 데이터 수집
schemas_data = [
    {"db": "postgres", "name": "public"},
    {"db": "postgres", "name": "sales"}
]

# 2. 테이블 데이터 수집
tables_data = [
    {
        "db": "postgres",
        "schema": "public",
        "name": "users",
        "description": "사용자 테이블",  # DDL comment
        "description_source": "ddl",     # 출처 표시
        "table_type": "BASE TABLE"
    }
]

# 3. 컬럼 데이터 수집
columns_data = [
    {
        "fqn": "public.users.id",  # Fully Qualified Name
        "name": "id",
        "dtype": "INTEGER",
        "description": "ID",
        "description_source": "ddl",
        "nullable": False,
        "table_db": "postgres",
        "table_schema": "public",
        "table_name": "users",
        "pk_constraint": "users_pkey"  # PK인 경우
    }
]

# 4. FK 데이터 수집
fks_data = [
    {
        "from_db": "postgres",
        "from_schema": "public",
        "from_table": "users",
        "from_column": "dept_id",
        "to_db": "postgres",
        "to_schema": "public",
        "to_table": "departments",
        "to_column": "id"
    }
]
```

#### 4. Neo4j 저장 (UNWIND 배치)
```cypher
# 1. 스키마 노드 생성
UNWIND $items AS item
MERGE (s:Schema {db: item.db, name: item.name})
RETURN s

# 2. 테이블 노드 생성 (MERGE - description 보존)
UNWIND $items AS item
MERGE (t:Table {db: item.db, schema: item.schema, name: item.name})
ON CREATE SET 
    t.description = item.description,
    t.description_source = item.description_source,
    t.table_type = item.table_type,
    t.analyzer_description = ''
ON MATCH SET
    t.description = CASE 
        WHEN t.description IS NULL OR t.description = '' 
        THEN item.description 
        ELSE t.description  -- 기존값 보존
    END

# 3. 테이블-스키마 관계
UNWIND $items AS item
MATCH (t:Table {db: item.db, schema: item.schema, name: item.name})
MATCH (s:Schema {db: item.db, name: item.schema})
MERGE (t)-[:BELONGS_TO]->(s)

# 4. 컬럼 노드 생성 (MERGE - description 보존)
UNWIND $items AS item
MERGE (c:Column {fqn: item.fqn})
ON CREATE SET 
    c.name = item.name,
    c.dtype = item.dtype,
    c.description = item.description,
    c.description_source = item.description_source,
    c.nullable = item.nullable,
    c.analyzer_description = ''
ON MATCH SET
    c.description = CASE 
        WHEN c.description IS NULL OR c.description = '' 
        THEN item.description 
        ELSE c.description  -- 기존값 보존
    END

# 5. 테이블-컬럼 관계
UNWIND $items AS item
MATCH (t:Table {db: item.table_db, schema: item.table_schema, name: item.table_name})
MATCH (c:Column {fqn: item.fqn})
MERGE (t)-[:HAS_COLUMN]->(c)

# 6. FK 관계
UNWIND $items AS item
MATCH (t1:Table {db: item.from_db, schema: item.from_schema, name: item.from_table})
MATCH (t2:Table {db: item.to_db, schema: item.to_schema, name: item.to_table})
MERGE (t1)-[r:FK_TO_TABLE {sourceColumn: item.from_column, targetColumn: item.to_column}]->(t2)
ON CREATE SET r.type = 'many_to_one', r.source = 'ddl'
```

### 노드 속성

#### Table 노드
- `db`: 데이터베이스명 (예: "postgres")
- `schema`: 스키마명 (예: "public")
- `name`: 테이블명 (예: "users")
- `description`: 테이블 설명 (DDL comment)
- `description_source`: "ddl" (DDL에서 온 경우)
- `analyzer_description`: AI 분석 설명 (Phase 3에서 업데이트)
- `table_type`: "BASE TABLE", "VIEW" 등

#### Column 노드
- `fqn`: Fully Qualified Name (예: "public.users.id")
- `name`: 컬럼명
- `dtype`: 데이터 타입 (예: "INTEGER", "VARCHAR(100)")
- `description`: 컬럼 설명 (DDL comment)
- `description_source`: "ddl"
- `analyzer_description`: AI 분석 설명 (Phase 3에서 업데이트)
- `nullable`: boolean
- `pk_constraint`: PK 제약조건명 (PK인 경우)

### 중요 사항
- **MERGE 사용**: 테이블이 이미 존재하면 `description`은 보존하고, `analyzer_description`만 업데이트
- **name_case 적용**: `nameCase` 옵션에 따라 대소문자 변환 (uppercase, lowercase, original)

---

## Phase 1: AST 그래프 생성

### 목적
AST JSON 파일을 읽어서 정적 그래프 구조를 Neo4j에 생성합니다.

### 처리 방식
- **병렬 처리**: 모든 AST 파일을 동시에 처리 (Semaphore로 동시성 제어)
- **정적 분석**: LLM 호출 없이 AST 구조만 파싱

### 상세 흐름

#### 1. AST 파일 로드 (병렬)
```python
# unified_analyzer.py:949-989
async def _load_all_files(file_names, config):
    async def load_single(directory, json_file_name):
        ast_path = os.path.join(config.dirs["analysis"], directory, json_file_name)
        
        async with aiofiles.open(ast_path, "r", encoding="utf-8") as ast_file:
            ast_content = await ast_file.read()
            ast_data = json.loads(ast_content)
            
            # ⚠️ source/ 폴더는 읽지 않음
            # AST JSON의 code 필드에서 코드 추출
            code = ast_data.get("code") or ast_data.get("content") or ""
            source_lines = code.split('\n') if code else []
            
            return FileAnalysisContext(
                directory=directory,
                file_name=ast_data.get("fileName") or base_name,
                ast_data=ast_data,
                source_lines=source_lines,
            )
    
    # 모든 파일 병렬 로드
    tasks = [load_single(d, f) for d, f in file_names]
    return await asyncio.gather(*tasks)
```

#### 2. AST 노드 추출
```python
# ast_processor.py:92-145
def _extract_nodes(self, node, parent=None, sibling_index=0):
    node_type = node.get("type", "").upper()
    start_line = node.get("startLine", 1)
    
    # 분석 대상 노드만 수집
    if node_type in self.ANALYZABLE_TYPES:
        # name 속성 처리
        node_name = node.get("name")
        if not node_name:
            # name이 없으면 type[startLine] 형식으로 지정
            node_name = f"{node_type}[{start_line}]"
        
        extracted = {
            "type": node_type,
            "name": node_name,
            "startLine": start_line,
            "endLine": node.get("endLine", self.last_line),
            "code": node.get("code", ""),
            "signature": node.get("signature", ""),
            "modifiers": node.get("modifiers", []),
            "returnType": node.get("returnType", ""),
            "parameters": node.get("parameters", []),
            "genericType": node.get("genericType", ""),
            "extendsType": node.get("extendsType", ""),
            "implementsTypes": node.get("implementsTypes", []),
            "fieldType": node.get("fieldType", ""),
            "schema": node.get("schema", self.default_schema),
            "parent": parent,
            "sibling_index": sibling_index,  # 형제 순서
        }
        
        # 코드가 없으면 소스에서 추출
        if not extracted["code"]:
            extracted["code"] = self._get_code_range(
                extracted["startLine"],
                extracted["endLine"]
            )
        
        self._nodes.append(extracted)
        
        # 최상위 노드 저장
        if node_type in self.TOP_LEVEL_TYPES:
            self._top_level_node = extracted
        
        parent = extracted
    
    # 자식 노드 처리 (재귀)
    children = node.get("children", [])
    for idx, child in enumerate(children):
        self._extract_nodes(child, parent, idx)
```

#### 3. 정적 그래프 쿼리 생성
```python
# ast_processor.py:153-246
def build_static_graph_queries(self):
    queries = []
    
    # 최상위 노드 생성 (PROCEDURE, FUNCTION, CLASS 등)
    top_node = self._top_level_node or self._nodes[0]
    top_type = top_node["type"]
    
    # 타입별 속성 설정
    props = {
        "file_name": escape_for_cypher(self.file_name),
        "directory": escape_for_cypher(self.directory),
        "startLine": top_node["startLine"],
        "endLine": top_node["endLine"],
    }
    
    if top_type in {"PROCEDURE", "FUNCTION", "TRIGGER"}:
        props["procedure_name"] = escape_for_cypher(top_node["name"])
        props["schema"] = escape_for_cypher(top_node["schema"])
    elif top_type in {"CLASS", "INTERFACE", "ENUM"}:
        props["class_name"] = escape_for_cypher(top_node["name"])
        if top_node["extendsType"]:
            props["extends"] = escape_for_cypher(top_node["extendsType"])
        if top_node["implementsTypes"]:
            props["implements"] = [escape_for_cypher(i) for i in top_node["implementsTypes"]]
    
    # 최상위 노드 MERGE
    query = f"""
        MERGE (n:{top_type} {{file_name: '{escape_for_cypher(self.file_name)}'}})
        SET n.file_name = '{escape_for_cypher(self.file_name)}',
            n.directory = '{escape_for_cypher(self.directory)}',
            n.startLine = {top_node['startLine']},
            n.endLine = {top_node['endLine']},
            ...
        RETURN n
    """
    queries.append(query)
    
    # 하위 노드 생성 (DML, METHOD 등)
    for node in self._nodes:
        if node == top_node:
            continue
        
        child_query = f"""
            MATCH (p:{top_type} {{file_name: '{escape_for_cypher(self.file_name)}'}})
            MERGE (c:{node['type']} {{
                file_name: '{escape_for_cypher(self.file_name)}',
                startLine: {node['startLine']},
                endLine: {node['endLine']}
            }})
            SET c.name = '{escape_for_cypher(node['name'])}',
                ...
            MERGE (p)-[:HAS_CHILD]->(c)
            RETURN c
        """
        queries.append(child_query)
    
    return queries
```

#### 4. Neo4j 저장 (병렬)
```python
# unified_analyzer.py:995-1126
async def _run_phase1(contexts, client, config, stats):
    async def process_file(ctx):
        async with self._file_semaphore:  # 동시성 제어
            processor = UnifiedAstProcessor(...)
            ctx.processor = processor
            
            # 정적 그래프 생성
            queries = processor.build_static_graph_queries()
            
            # Neo4j 저장
            async with self._cypher_lock:
                async for batch_result in client.run_graph_query(queries):
                    # 노드/관계 수집
                    for node in batch_result.get("Nodes", []):
                        all_nodes[node["Node ID"]] = node
                    for rel in batch_result.get("Relationships", []):
                        all_relationships[rel["Relationship ID"]] = rel
            
            ctx.status = FileStatus.PH1_OK
    
    # 모든 파일 병렬 처리
    tasks = [asyncio.create_task(process_file(ctx)) for ctx in contexts]
    
    # 결과 수신 및 스트리밍
    while completed < total:
        result = await results_queue.get()
        # 스트리밍 응답 전송
        yield emit_data(graph=result["graph"], ...)
```

### 노드 속성

#### PROCEDURE/FUNCTION 노드
- `file_name`: 파일명
- `directory`: 디렉토리
- `procedure_name`: 프로시저/함수명
- `schema`: 스키마명
- `startLine`, `endLine`: 코드 범위
- `signature`: 시그니처 (선택)
- `returnType`: 반환 타입 (선택)

#### CLASS/INTERFACE 노드
- `file_name`: 파일명
- `directory`: 디렉토리
- `class_name`: 클래스/인터페이스명
- `extends`: 상속 타입 (선택)
- `implements`: 구현 인터페이스 리스트 (선택)
- `startLine`, `endLine`: 코드 범위

#### DML 노드 (SELECT, INSERT, UPDATE, DELETE 등)
- `file_name`: 파일명
- `startLine`, `endLine`: 코드 범위
- `name`: 노드명 (없으면 `type[startLine]`)

### 중요 사항
- **Phase 1 실패 파일은 Phase 2 스킵**: 토큰 절감을 위해 실패한 파일은 LLM 분석하지 않음
- **병렬 처리**: `settings.concurrency.file_concurrency` 개수만큼 동시 처리
- **Semaphore 사용**: 동시성 제어로 리소스 과부하 방지

---

## Phase 2: LLM 분석

### 목적
Phase 1에서 생성된 노드들을 LLM으로 분석하여 summary, calls, is_db_related 등을 생성합니다.

### 처리 방식
- **병렬 처리**: Phase 1 성공 파일들을 동시에 처리
- **배치 처리**: 토큰 기준으로 노드들을 배치로 묶어서 LLM 호출

### 상세 흐름

#### 1. 분석 대상 노드 수집
```python
# ast_processor.py:262-279
async def run_llm_analysis(self):
    # 분석 대상 노드만 필터링
    analyzable = [
        n for n in self._nodes 
        if n["type"] in self.ANALYZABLE_TYPES
    ]
    
    # ANALYZABLE_TYPES = {
    #   "PROCEDURE", "FUNCTION", "TRIGGER", "CLASS", "INTERFACE",
    #   "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE",
    #   "METHOD", "CONSTRUCTOR", "FIELD", "IF", "LOOP", ...
    # }
```

#### 2. 배치 분할 (토큰 기준)
```python
# ast_processor.py:373-398
def _create_analysis_batches(self, nodes, max_tokens=3000):
    batches = []
    current_batch = []
    current_tokens = 0
    
    for node in nodes:
        code = node.get("code", "")
        node_tokens = calculate_code_token(code)  # tiktoken 사용
        
        # 토큰 합계가 max_tokens 초과하면 새 배치 시작
        if current_tokens + node_tokens > max_tokens and current_batch:
            batches.append(current_batch)
            current_batch = []
            current_tokens = 0
        
        current_batch.append(node)
        current_tokens += node_tokens
    
    if current_batch:
        batches.append(current_batch)
    
    return batches
```

**큰 노드 vs 작은 노드 처리**:
- **작은 노드**: 여러 개를 하나의 배치로 묶어서 LLM 호출 (토큰 효율)
- **큰 노드**: 하나만으로도 max_tokens 초과하면 단독 배치로 처리

#### 3. 컨텍스트 빌드
```python
# ast_processor.py:400-465
def _build_context(self, node):
    context_parts = []
    
    # 1. 부모 컨텍스트
    parent = node.get("parent")
    if parent:
        parent_info = []
        if parent.get("type"):
            parent_info.append(f"타입: {parent['type']}")
        if parent.get("name"):
            parent_info.append(f"이름: {parent['name']}")
        if parent.get("signature"):
            parent_info.append(f"시그니처: {parent['signature']}")
        
        if parent_info:
            context_parts.append(f"[부모] {' | '.join(parent_info)}")
    
    # 2. 형제 컨텍스트 (같은 레벨의 이전 노드들)
    sibling_contexts = self._build_sibling_context(node)
    if sibling_contexts:
        context_parts.append(f"[이전 형제 요약]\n{sibling_contexts}")
    
    return "\n".join(context_parts)

def _build_sibling_context(self, node):
    parent = node.get("parent")
    sibling_index = node.get("sibling_index", 0)
    
    if not parent or sibling_index == 0:
        return ""
    
    # 같은 부모를 가진 이전 형제 노드 찾기
    siblings = [
        n for n in self._nodes
        if n.get("parent") == parent 
        and n.get("sibling_index", 0) < sibling_index
    ]
    
    # 이전 형제들의 summary 또는 코드 수집 (최대 3개)
    sibling_summaries = []
    for sib in sorted(siblings, key=lambda x: x.get("sibling_index", 0))[-3:]:
        sib_name = sib.get("name", sib.get("type", "unknown"))
        sib_summary = sib.get("summary")
        
        if sib_summary:
            # summary가 있으면 사용 (이미 분석된 경우)
            sibling_summaries.append(f"- {sib_name}: {sib_summary}")
        else:
            # summary가 없으면 코드 첫 줄 제공 (아직 분석 안 된 경우)
            code = sib.get("code", "")
            first_line = code.split('\n')[0][:100] if code else ""
            sibling_summaries.append(f"- {sib_name}: {first_line}...")
    
    return "\n".join(sibling_summaries)
```

**부모-자식 처리 순서 (레거시 로직 통합 완료)**:

✅ **현재 통합 코드 (`analyzer/core/ast_processor.py`)**: 레거시 로직이 완전히 통합되었습니다.

**핵심 구조체:**
- `StatementNode` 클래스 (`analyzer/core/statement_node.py`): 
  - `completion_event`: 자식 완료 대기용 asyncio.Event
  - `context_ready_event`: 부모 컨텍스트 대기용 asyncio.Event
  - `get_compact_code()`: 자식을 summary로 치환
  - `get_skeleton_code()`: 자식을 ....로 압축
  - `get_ancestor_context()`: 조상 컨텍스트 수집

**Phase 1.5: 부모 컨텍스트 생성 (Top-down)**:
```python
async def _generate_parent_contexts(self) -> None:
    """Top-down 순서로 부모 노드들의 컨텍스트 생성"""
    # 컨텍스트 생성 대상 노드 (자식이 있고 분석 가능, 최상위 제외)
    parent_nodes = [
        n for n in self._nodes
        if n.needs_context_generation(self.CONTEXT_EXCLUDED_TYPES)
    ]
    parent_nodes.sort(key=lambda n: n.get_depth())  # 얕은 것 먼저
    
    for node in parent_nodes:
        if node.parent:
            await node.parent.context_ready_event.wait()  # 부모 컨텍스트 대기
        
        skeleton = node.get_skeleton_code()
        ancestor_ctx = node.get_ancestor_context()
        
        # parent_context.yaml 호출 (LLM으로 핵심 컨텍스트 추출)
        context = await self._extract_parent_context(skeleton, ancestor_ctx)
        node.context = context
        node.context_ready_event.set()  # 컨텍스트 준비 완료 신호
```

**배치 처리 - 자식 완료 대기**:
```python
async def _process_batch(self, batch: AnalysisBatch) -> Tuple[List[str], List[Dict]]:
    try:
        for node in batch.nodes:
            # 부모 컨텍스트 대기
            if node.parent:
                await node.parent.context_ready_event.wait()
            
            # 자식 완료 대기 (부모 노드인 경우)
            if node.has_children:
                for child in node.children:
                    await child.completion_event.wait()  # ⭐ 자식 완료 대기!
                    if not child.ok:
                        node.ok = False  # 에러 전파
        
        # LLM 분석 실행 (자식 summary가 get_compact_code에서 치환됨)
        code, context = batch.build_payload()
        result = await self._invoke_llm(code, context, batch.ranges)
        
        # summary 저장
        for node, analysis in zip(batch.nodes, result.get("analysis", [])):
            node.summary = analysis.get("summary", "")
    finally:
        for node in batch.nodes:
            node.completion_event.set()  # 완료 신호
```

**BatchPlanner (부모/리프 분리)**:
- 부모 노드 (`has_children=True`): 단독 배치로 분리 (자식 완료 후 실행)
- 리프 노드 (`has_children=False`): 토큰 한도 내에서 묶음 처리

- **노드 추출 순서**: `_extract_recursive()`는 재귀적으로 AST를 순회하며 `StatementNode` 트리를 구성합니다.
- **파일 단위 while문**: `unified_analyzer.py:1246`의 `while completed < total:` 루프는 **파일 단위** 완료를 기다리는 것입니다.
- **최상위 노드 요약**: `generate_summary()` 함수에서 하위 노드들의 summary를 수집하여 최상위 노드 요약을 생성합니다.

**형제 노드 처리**:
- 형제 노드의 `summary`가 있으면 사용 (이미 분석된 경우)
- 없으면 코드 첫 줄 제공 (아직 분석 안 된 경우)
- **순서 보장**: `sibling_index`로 형제 순서 관리
- **최대 3개**: 최근 3개 형제 노드만 컨텍스트에 포함

**get_compact_code() - 자식 summary 치환**:
```python
# statement_node.py
def get_compact_code(self) -> str:
    """자식 요약을 포함한 부모 코드(LLM 입력용)를 생성합니다."""
    if not self.children:
        return self.code
    
    result_lines = []
    sorted_children = sorted(self.children, key=lambda child: child.start_line)
    
    for child in sorted_children:
        # 자식 이전의 부모 코드 그대로 복사
        # ...
        
        # 자식 구간은 summary로 대체 (없으면 원문 보관)
        if child.summary:
            summary_line = f"{child.start_line}~{child.end_line}: {child.summary.strip()}"
        else:
            # summary가 없으면 원문 보관
            summary_line = '\n'.join(f"{ln}: {text}" for ln, text in child.lines)
        
        result_lines.append(summary_line)
    
    return '\n'.join(result_lines)
```

**최상위 노드 요약 (별도 처리)**:
```python
# ast_processor.py
async def generate_summary(self):
    """최상위 노드 요약 생성 - 하위 노드들의 summary 수집"""
    if not self._top_level_node:
        return None
    
    # 하위 노드들의 summary 수집
    child_summaries = [
        node.summary for node in self._nodes
        if node != self._top_level_node and node.summary
    ]
    
    # LLM으로 최상위 노드 요약 생성
    result = await self._rule_loader.execute("summary", {
        "summaries": "\n".join(f"- {s}" for s in child_summaries),
        "locale": self.locale,
    }, self.api_key)
    
    summary = result.get("summary", "")
    self._top_level_node.summary = summary
    return summary
```
- 최상위 노드(PROCEDURE, FUNCTION, CLASS 등)의 요약은 별도로 처리됩니다.
- 하위 노드들의 `summary`를 수집한 후 LLM으로 최상위 노드 요약을 생성합니다.
- 이 단계는 Phase 2의 일반 노드 분석과는 별도로 실행됩니다.

#### 4. LLM 호출
```python
# ast_processor.py:291-325
for batch_id, batch in enumerate(batches, 1):
    # 컨텍스트 준비 (배치의 첫 노드 기준)
    context = self._build_context(batch[0]) if batch else ""
    
    # 분석 범위 준비
    ranges = [
        {
            "startLine": n["startLine"],
            "endLine": n["endLine"],
            "type": n["type"],
            "name": n["name"],
        }
        for n in batch
    ]
    
    # 코드 추출 (배치 전체 범위)
    code = self._get_code_range(
        min(n["startLine"] for n in batch),
        max(n["endLine"] for n in batch)
    )
    
    # LLM 호출
    result = await asyncio.to_thread(
        loader.execute,
        "analysis",  # rules/framework/analysis.yaml 또는 rules/dbms/analysis.yaml
        {
            "code": code,
            "ranges": json.dumps(ranges, ensure_ascii=False),
            "count": len(ranges),
            "context": context,
            "locale": self.locale,
        },
        self.api_key,
    )
```

**LLM 입력값**:
```json
{
  "code": "전체 코드 (배치 범위)",
  "ranges": "[{\"startLine\": 10, \"endLine\": 20, \"type\": \"SELECT\", \"name\": \"SELECT[10]\"}, ...]",
  "count": 3,
  "context": "[부모] 타입: PROCEDURE | 이름: get_user\n[이전 형제 요약]\n- DECLARE[5]: 변수 선언\n- IF[7]: 조건 체크",
  "locale": "ko"
}
```

**LLM 출력값** (JSON):
```json
{
  "analysis": [
    {
      "summary": "사용자 정보를 조회하는 SELECT 문",
      "calls": ["get_user_profile"],
      "is_db_related": true
    },
    {
      "summary": "변수 할당",
      "calls": [],
      "is_db_related": false
    }
  ]
}
```

#### 5. 결과 처리
```python
# ast_processor.py:327-360
analysis_results = result.get("analysis", [])

for node, analysis in zip(batch, analysis_results):
    summary = analysis.get("summary", "")
    calls = analysis.get("calls", [])
    is_db_related = analysis.get("is_db_related", False)
    
    # Neo4j 업데이트 쿼리 생성
    query = f"""
        MATCH (n:{node['type']} {{
            file_name: '{escape_for_cypher(self.file_name)}',
            startLine: {node['startLine']},
            endLine: {node['endLine']}
        }})
        SET n.summary = '{escape_for_cypher(summary)}',
            n.calls = {json.dumps(calls)},
            n.is_db_related = {str(is_db_related).lower()}
        RETURN n
    """
    queries.append(query)
    
    # DB 의심노드 저장 (메모리)
    if is_db_related:
        db_suspect_store.add_from_llm_result(
            file_name=self.file_name,
            start_line=node["startLine"],
            end_line=node["endLine"],
            summary=summary,
            node_type=node["type"],
            code=node["code"],
            calls=calls,
        )
```

### 노드 속성 업데이트

#### 모든 분석 대상 노드에 추가되는 속성
- `summary`: LLM 분석 요약 (한국어 또는 영어)
- `calls`: 호출된 프로시저/함수 목록
- `is_db_related`: DB 관련 여부 (boolean)

### DB 의심노드 저장
```python
# store/db_suspect_store.py:103-139
def add_from_llm_result(...):
    node = DbSuspectNode.from_llm_result(
        file_name=file_name,
        start_line=start_line,
        end_line=end_line,
        summary=summary,
        node_type=node_type,
        code=code,
        calls=calls,
    )
    self._nodes[node.node_id] = node
    return node.node_id
```

**DbSuspectNode 속성**:
- `node_id`: UUID
- `file_name`: 파일명
- `start_line`, `end_line`: 코드 범위
- `node_type`: 노드 타입 (SELECT, INSERT 등)
- `summary`: LLM 분석 요약
- `code`: 원본 코드
- `calls`: 호출된 프로시저/함수
- `tables`: 식별된 테이블 목록 (Phase 6에서 채움)
- `columns`: 식별된 컬럼 목록 (Phase 6에서 채움)
- `vector`: 임베딩 벡터 (Phase 6에서 생성)

### 중요 사항
- **배치 처리**: 토큰 기준으로 노드 묶기 (max_tokens=3000)
- **컨텍스트 전달**: 부모 + 형제 컨텍스트 제공
- **자식 요약 대기**: 형제 노드의 summary가 있으면 사용, 없으면 코드 첫 줄 제공
- **병렬 처리**: Phase 1 성공 파일들을 동시에 처리
- **DB 의심노드 수집**: `is_db_related=true`인 노드는 메모리에 저장 (Neo4j 아님)

---

## Phase 2-2: 비정형 문서 처리

### 목적
`docs/` 폴더의 비정형 문서(마크다운, 텍스트 등)를 청킹하고 벡터라이징하여 그래프에 저장합니다.

### 처리 방식
- **병렬 처리**: 모든 문서를 동시에 처리
- **청킹**: 문서를 작은 청크로 분할
- **벡터라이징**: 각 청크를 임베딩 벡터로 변환

### 상세 흐름

```python
# unified_analyzer.py:1307-1344
async def _run_docs_phase(...):
    docs_dir = config.dirs.get("docs", "")
    
    # docs 파일 목록 조회
    doc_files = []
    for root, _, files in os.walk(docs_dir):
        for f in files:
            if f.endswith((".txt", ".md", ".csv", ".json")):
                doc_files.append(os.path.join(root, f))
    
    # TODO: 문서 청킹 및 벡터라이징 구현
    # 현재는 플레이스홀더
```

### 예상 구현
1. 문서 읽기
2. 텍스트 청킹 (예: 500자 단위)
3. 각 청크를 임베딩 벡터로 변환
4. Document 노드 생성 및 저장
5. 벡터 검색 가능하도록 설정

---

## Phase 3: 테이블/컬럼 설명 보강

### 목적
LLM 분석 결과를 테이블/컬럼 노드의 `analyzer_description`에 반영합니다.

### 처리 방식
- **순차 처리**: Neo4j 쿼리로 순차 처리

### 상세 흐름

```python
# unified_analyzer.py:246-257
# 현재는 플레이스홀더
yield emit_message("   ✅ 테이블/컬럼 설명 보강 완료")
```

### 예상 구현
1. PROCEDURE/FUNCTION 노드에서 테이블/컬럼 참조 추출
2. 해당 테이블/컬럼 노드의 `analyzer_description` 업데이트
3. `description`은 보존 (DDL에서 온 경우)

---

## Phase 4: 벡터라이징

### 목적
테이블/컬럼 노드의 description을 임베딩 벡터로 변환하여 벡터 검색을 가능하게 합니다.

### 처리 방식
- **배치 처리**: 50개씩 묶어서 OpenAI Embedding API 호출

### 상세 흐름

#### 1. 테이블 벡터라이징
```python
# unified_analyzer.py:1370-1452
# 1. 벡터화 대상 테이블 조회
table_query = """
    MATCH (t:Table)
    WHERE (t.vector IS NULL OR size(t.vector) = 0)
      AND (t.description IS NOT NULL OR t.analyzed_description IS NOT NULL)
    RETURN elementId(t) AS tid,
           t.name AS name,
           t.schema AS schema,
           trim(
             coalesce(t.description, '') +
             CASE WHEN t.analyzed_description IS NOT NULL AND t.analyzed_description <> ''
                  THEN ' | AI 분석: ' + t.analyzed_description
                  ELSE ''
             END
           ) AS description
    ORDER BY t.schema, t.name
"""

# 2. 배치 처리 (50개씩)
batch_size = 50
for batch_idx in range(0, total_tables, batch_size):
    batch = tables[batch_idx:batch_idx + batch_size]
    
    # 텍스트 포맷팅
    texts = []
    for item in batch:
        text = embedding_client.format_table_text(
            table_name=item.get("name", ""),
            description=item.get("description", "")
        )
        texts.append(text)
    
    # 임베딩 생성
    vectors = await embedding_client.embed_batch(texts)
    
    # Neo4j 업데이트
    update_query = """
        UNWIND $items AS item
        MATCH (t) WHERE elementId(t) = item.tid
        SET t.vector = item.vector
        RETURN t
    """
    await client.execute_with_params(update_query, {"items": vector_updates})
```

#### 2. 컬럼 벡터라이징
```python
# unified_analyzer.py:1458-1539
# 테이블과 동일한 방식으로 처리
column_query = """
    MATCH (t:Table)-[:HAS_COLUMN]->(c:Column)
    WHERE (c.vector IS NULL OR size(c.vector) = 0)
      AND (c.description IS NOT NULL OR c.analyzed_description IS NOT NULL)
    RETURN elementId(c) AS cid,
           c.name AS column_name,
           t.name AS table_name,
           coalesce(c.dtype, '') AS dtype,
           trim(
             coalesce(c.description, '') +
             CASE WHEN c.analyzed_description IS NOT NULL AND c.analyzed_description <> ''
                  THEN ' | AI 분석: ' + c.analyzed_description
                  ELSE ''
             END
           ) AS description
    ORDER BY t.schema, t.name, c.name
"""
```

### 노드 속성 업데이트
- `vector`: 임베딩 벡터 (1536차원, float 배열)

---

## Phase 5: 리니지 분석

### 목적
ETL 패턴을 감지하여 데이터 리니지 관계를 생성합니다.

### 처리 방식
- **순차 처리**: Neo4j에서 PROCEDURE/FUNCTION 노드를 조회하여 순차 분석

### 상세 흐름

```python
# unified_analyzer.py:1545-1639
# 1. Neo4j에서 PROCEDURE/FUNCTION 노드의 코드 조회
query = """
    MATCH (n)
    WHERE (n:PROCEDURE OR n:FUNCTION) AND n.code IS NOT NULL
    RETURN n.file_name AS file_name, n.code AS code, n.procedure_name AS name
"""

# 2. ETL 패턴 분석
lineage_analyzer = LineageAnalyzer(dbms="oracle")
for node in nodes:
    lineages = lineage_analyzer.analyze_sql_content(code, file_name)
    etl_lineages = [l for l in lineages if l.is_etl]
    
    if etl_lineages:
        all_lineages.extend(etl_lineages)

# 3. Neo4j 저장
result = await lineage_analyzer.save_lineage_to_neo4j(
    client=client,
    lineage_list=all_lineages,
    file_name="",
    name_case=name_case,
)
```

### 생성되는 관계
- `ETL_READS`: ETL 프로시저가 읽는 테이블
- `ETL_WRITES`: ETL 프로시저가 쓰는 테이블
- `DATA_FLOWS_TO`: 데이터 흐름 관계

---

## Phase 6: React Framework

### 목적
DB 의심노드에서 테이블 관계를 식별하고 Cypher 쿼리로 저장합니다.

### 처리 방식
- **순차 처리**: DB 의심노드를 하나씩 분석

### 상세 흐름

#### 1. DB 의심노드 수집
```python
# analyzer/react/agent.py:63-81
nodes = self.store.get_all_nodes()  # DbSuspectStore에서
self.state.db_suspect_count = len(nodes)
```

#### 2. 테이블 관계 분석
```python
# analyzer/react/agent.py:125-167
async def _analyze_node(self, node: DbSuspectNode):
    # Summary에서 테이블명 추출
    tables = extract_tables_from_summary(node.summary)
    
    # DML 타입 추출
    dml_type = extract_dml_type(node.summary)
    rel_type = self._get_relation_type(dml_type)
    
    # 관계 생성
    for table in tables:
        relations.append(TableRelation(
            source_table=node.file_name,
            target_table=table,
            relation_type=rel_type,  # READS_FROM, WRITES_TO, REFERENCES
            confidence=0.9,
            source_node_id=node.node_id,
        ))
```

#### 3. Cypher 쿼리 생성 및 실행
```python
# analyzer/react/agent.py:181-220
def _prepare_cypher_data(self):
    # 중복 제거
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
            })
    
    return data

async def _execute_batch_cypher(self, cypher_data):
    query = """
        UNWIND $items AS item
        MATCH (s:PROCEDURE {file_name: item.source})
        MATCH (t:Table {name: item.target})
        MERGE (s)-[r:READS_FROM]->(t)
        ON CREATE SET r.confidence = item.confidence
        RETURN s, r, t
    """
    await client.execute_with_params(query, {"items": cypher_data})
```

### 생성되는 관계
- `READS_FROM`: SELECT, find(), query() 등
- `WRITES_TO`: INSERT, UPDATE, DELETE, save(), delete() 등
- `FK_TO_TABLE`: 외래키 관계
- `REFERENCES`: 일반 참조 관계

---

## Phase 7: User Story 문서 생성

### 목적
분석된 프로시저/클래스에서 User Story 문서를 생성합니다.

### 처리 방식
- **순차 처리**: Neo4j 쿼리로 조회 후 문서 생성

### 상세 흐름

```python
# unified_analyzer.py:345-408
async def build_user_story_doc(self, client, config):
    query = """
        MATCH (n)
        WHERE (n:PROCEDURE OR n:FUNCTION OR n:TRIGGER OR n:CLASS OR n:INTERFACE)
          AND n.summary IS NOT NULL
        OPTIONAL MATCH (n)-[:HAS_USER_STORY]->(us:UserStory)
        OPTIONAL MATCH (us)-[:HAS_AC]->(ac:AcceptanceCriteria)
        ...
        RETURN n.procedure_name AS name,
               n.summary AS summary,
               user_stories AS user_stories,
               labels(n)[0] AS type
        ORDER BY n.file_name, n.startLine
    """
    
    results = await client.execute_queries([query])
    
    # User Story 문서 생성
    doc = generate_user_story_document(
        results=filtered,
        source_name="ROBO",
        source_type="코드 분석",
    )
    
    return doc
```

---

## 병렬 처리 vs 순차 처리

### 병렬 처리 구간

#### Phase 1: AST 그래프 생성
- **방식**: 모든 AST 파일을 동시에 처리
- **제어**: `asyncio.Semaphore(settings.concurrency.file_concurrency)`
- **기본값**: `file_concurrency = 5` (5개 파일 동시 처리)

```python
async def process_file(ctx):
    async with self._file_semaphore:  # 동시성 제어
        # 파일 처리
        ...
```

#### Phase 2: LLM 분석
- **방식**: Phase 1 성공 파일들을 동시에 처리
- **제어**: 동일한 Semaphore 사용
- **배치 내부**: 순차 처리 (배치 단위로 LLM 호출)

### 순차 처리 구간

#### Phase 0: DDL 처리
- **이유**: 파일 간 의존성 없음, 순차 처리로 충분

#### Phase 3: 테이블/컬럼 설명 보강
- **이유**: Neo4j 쿼리 기반, 순차 처리

#### Phase 4: 벡터라이징
- **방식**: 배치 처리 (50개씩)
- **이유**: OpenAI API 호출 제한 고려

#### Phase 5: 리니지 분석
- **이유**: ETL 패턴 분석은 순차 처리로 충분

#### Phase 6: React Framework
- **이유**: DB 의심노드 분석은 순차 처리로 충분

#### Phase 7: User Story 문서 생성
- **이유**: 문서 생성은 순차 처리로 충분

---

## 노드 속성 처리 상세

### 속성 출처

#### DDL에서 온 속성
- `description`: DDL comment
- `description_source`: "ddl"
- `dtype`: 컬럼 데이터 타입
- `nullable`: 컬럼 nullable 여부

#### AST에서 온 속성
- `file_name`: 파일명
- `directory`: 디렉토리
- `startLine`, `endLine`: 코드 범위
- `procedure_name`: 프로시저명
- `class_name`: 클래스명
- `signature`: 시그니처
- `code`: 원본 코드

#### LLM 분석에서 온 속성
- `summary`: LLM 분석 요약
- `calls`: 호출된 프로시저/함수 목록
- `is_db_related`: DB 관련 여부
- `analyzer_description`: AI 분석 설명 (테이블/컬럼)

#### 벡터라이징에서 온 속성
- `vector`: 임베딩 벡터

### 속성 업데이트 규칙

#### MERGE 시 속성 보존
```cypher
MERGE (t:Table {db: $db, schema: $schema, name: $name})
ON CREATE SET 
    t.description = $description,  -- DDL에서 온 경우
    t.analyzer_description = ''
ON MATCH SET
    t.description = CASE 
        WHEN t.description IS NULL OR t.description = '' 
        THEN $description 
        ELSE t.description  -- 기존값 보존
    END
```

#### 업데이트 우선순위
1. **DDL description**: 최우선 보존
2. **analyzer_description**: 항상 업데이트 가능
3. **기타 속성**: 덮어쓰기 가능

---

## 큰 노드 vs 작은 노드 처리

### 배치 분할 로직

```python
def _create_analysis_batches(self, nodes, max_tokens=3000):
    batches = []
    current_batch = []
    current_tokens = 0
    
    for node in nodes:
        code = node.get("code", "")
        node_tokens = calculate_code_token(code)
        
        # 토큰 합계가 max_tokens 초과하면 새 배치 시작
        if current_tokens + node_tokens > max_tokens and current_batch:
            batches.append(current_batch)
            current_batch = []
            current_tokens = 0
        
        current_batch.append(node)
        current_tokens += node_tokens
    
    if current_batch:
        batches.append(current_batch)
    
    return batches
```

### 시나리오

#### 작은 노드들 (토큰 < 1000)
- **처리**: 여러 개를 하나의 배치로 묶음
- **예시**: 10개 노드 (각 200 토큰) → 1개 배치 (2000 토큰)

#### 큰 노드 (토큰 > 3000)
- **처리**: 단독 배치로 처리
- **예시**: 1개 노드 (5000 토큰) → 1개 배치 (5000 토큰)

#### 혼합 시나리오
- **처리**: 작은 노드들을 먼저 묶고, 큰 노드는 단독 처리
- **예시**: 
  - 배치 1: [노드1(200), 노드2(300), 노드3(2500)] → 3000 토큰
  - 배치 2: [노드4(5000)] → 5000 토큰 (단독)
  - 배치 3: [노드5(100), 노드6(200)] → 300 토큰

### 코드 추출

```python
# 배치 전체 범위로 코드 추출
code = self._get_code_range(
    min(n["startLine"] for n in batch),
    max(n["endLine"] for n in batch)
)
```

**큰 노드**: 전체 코드가 LLM에 전달됨
**작은 노드들**: 배치 범위의 코드가 LLM에 전달됨

---

## 데이터 흐름 다이어그램

```
[입력]
├── analysis/*.json (AST JSON)
├── ddl/*.sql (DDL 파일)
└── docs/*.md (비정형 문서)

[Phase 0: DDL 처리]
ddl/*.sql
  → 정적 파서 (regex_parse_ddl)
  → Table/Column/Schema 노드 생성
  → Neo4j 저장 (UNWIND 배치)

[Phase 1: AST 그래프 생성]
analysis/*.json (병렬)
  → UnifiedAstProcessor._extract_nodes()
  → 노드 추출 (type, name, startLine, endLine, code, ...)
  → build_static_graph_queries()
  → Cypher 쿼리 생성
  → Neo4j 저장 (병렬)

[Phase 2: LLM 분석 (레거시 로직 통합)]
Phase 1 성공 파일들 (병렬)
  → UnifiedAstProcessor.run_llm_analysis()
  → [Phase 1.5] 부모 컨텍스트 생성 (Top-down, parent_context.yaml)
     ├── 부모 노드들 깊이순 정렬 (얕은 것 먼저)
     ├── get_skeleton_code() → 자식을 ....로 압축
     ├── get_ancestor_context() → 조상 컨텍스트 수집
     └── parent_context.yaml LLM 호출 → context 저장 → context_ready_event.set()
  → 배치 분할 (BatchPlanner: 부모/리프 분리)
     ├── 부모 노드 (has_children=True): 단독 배치
     └── 리프 노드 (has_children=False): 토큰 한도 내 묶음
  → _process_batch() 실행:
     ├── context_ready_event.wait() (부모 컨텍스트 대기)
     ├── completion_event.wait() (자식 완료 대기) ⭐
     ├── get_compact_code() (자식 summary 치환)
     ├── LLM 호출 (analysis.yaml)
     ├── node.summary 저장
     └── completion_event.set() (완료 신호)
  → 결과 처리:
     ├── Neo4j 업데이트 (summary, calls, is_db_related)
     └── DB 의심노드 저장 (db_suspect_store, 메모리)

[Phase 2-2: 비정형 문서 처리]
docs/*.md (병렬)
  → 문서 청킹
  → 벡터라이징
  → Document 노드 생성
  → Neo4j 저장

[Phase 3: 테이블/컬럼 설명 보강]
Neo4j 쿼리
  → PROCEDURE/FUNCTION 노드에서 테이블/컬럼 참조 추출
  → Table/Column 노드의 analyzer_description 업데이트

[Phase 4: 벡터라이징]
Neo4j 쿼리 (배치)
  → Table/Column 노드 조회 (vector IS NULL)
  → OpenAI Embedding API 호출 (50개씩)
  → vector 속성 업데이트

[Phase 5: 리니지 분석]
Neo4j 쿼리
  → PROCEDURE/FUNCTION 노드의 code 조회
  → LineageAnalyzer.analyze_sql_content()
  → ETL 패턴 감지
  → ETL_READS, ETL_WRITES, DATA_FLOWS_TO 관계 생성

[Phase 6: React Framework]
db_suspect_store (메모리)
  → DB 의심노드 수집
  → ReactAgent._analyze_node()
  → 테이블 관계 추출 (extract_tables_from_summary)
  → Cypher 쿼리 생성
  → READS_FROM, WRITES_TO, REFERENCES 관계 생성

[Phase 7: User Story 문서 생성]
Neo4j 쿼리
  → PROCEDURE/FUNCTION/CLASS/INTERFACE 노드 조회
  → User Story 문서 생성 (generate_user_story_document)
  → 마크다운 반환

[출력]
├── Neo4j 그래프 (노드 + 관계)
├── DB 의심노드 (메모리, Phase 6 후 초기화)
└── User Story 문서 (마크다운)
```

---

## 요약

### 핵심 포인트

1. **입력 소스**: `analysis/`, `ddl/`, `docs/`만 사용 (source/ 폴더 쿼리 안 함)
2. **병렬 처리**: Phase 1, Phase 2는 병렬 처리 (Semaphore로 제어)
3. **배치 처리**: LLM 호출은 토큰 기준 배치로 묶어서 처리 (max_tokens=3000)
4. **컨텍스트 전달**: 부모 + 형제 컨텍스트 제공 (자식 요약 대기)
5. **큰 노드 vs 작은 노드**: 토큰 기준으로 배치 분할, 큰 노드는 단독 처리
6. **속성 보존**: DDL description은 보존, analyzer_description만 업데이트
7. **DB 의심노드**: 메모리에 저장 (Neo4j 아님), Phase 6에서 사용 후 초기화
8. **MERGE 사용**: 테이블/컬럼 노드는 MERGE로 중복 방지 및 속성 보존

### 성능 최적화

- **병렬 처리**: Phase 1, Phase 2에서 파일 단위 병렬 처리
- **배치 처리**: LLM 호출, 벡터라이징에서 배치 처리
- **토큰 최적화**: 배치 분할로 토큰 효율 극대화
- **캐싱**: LLM 응답 캐싱 (SQLite 기반)

### 확장성

- **언어 중립적**: 모든 언어에서 동일한 AST 구조 사용
- **플러그인 가능**: 새로운 노드 타입 추가 용이
- **설정 가능**: 동시성, 배치 크기 등 설정 가능

