"""React Agent 추출 도구

summary 텍스트에서 테이블/컬럼명을 추출합니다.
모든 언어(PL/SQL, Java, Kotlin, Python 등)에서 공통으로 사용.
"""

import re
from typing import List, Set, Tuple


# SQL 키워드 (테이블명으로 잘못 인식되지 않도록 제외)
SQL_KEYWORDS = {
    "SELECT", "FROM", "WHERE", "INSERT", "INTO", "UPDATE", "DELETE",
    "SET", "VALUES", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER",
    "ON", "AND", "OR", "NOT", "IN", "EXISTS", "BETWEEN", "LIKE",
    "ORDER", "BY", "GROUP", "HAVING", "LIMIT", "OFFSET", "AS",
    "CREATE", "TABLE", "VIEW", "INDEX", "DROP", "ALTER", "ADD",
    "COLUMN", "PRIMARY", "KEY", "FOREIGN", "REFERENCES", "UNIQUE",
    "NULL", "DEFAULT", "CHECK", "CONSTRAINT", "CASCADE", "RESTRICT",
    "MERGE", "USING", "WHEN", "MATCHED", "THEN", "ALL", "DISTINCT",
    "CASE", "ELSE", "END", "IF", "THEN", "BEGIN", "END", "DECLARE",
    "CURSOR", "FETCH", "OPEN", "CLOSE", "FOR", "LOOP", "WHILE",
    "PROCEDURE", "FUNCTION", "RETURN", "RETURNS", "CALL", "EXECUTE",
    "COMMIT", "ROLLBACK", "TRANSACTION", "SAVEPOINT", "GRANT", "REVOKE",
}

# Java/Kotlin/ORM 관련 키워드 (테이블명으로 오인 방지)
ORM_KEYWORDS = {
    "ENTITY", "REPOSITORY", "SERVICE", "CONTROLLER", "COMPONENT",
    "AUTOWIRED", "INJECT", "BEAN", "CONFIGURATION", "TRANSACTIONAL",
    "QUERY", "NATIVEQUERY", "JPQL", "CRITERIA", "SPECIFICATION",
    "PAGEABLE", "PAGE", "SORT", "OPTIONAL", "LIST", "SET", "MAP",
    "FINDBY", "FINDALL", "SAVE", "DELETE", "COUNT", "EXISTS",
}


def extract_tables_from_summary(summary: str) -> List[str]:
    """Summary 텍스트에서 테이블명 추출 (언어 중립적)
    
    지원하는 패턴:
    - SQL DML 패턴: FROM, INTO, UPDATE, DELETE, MERGE, JOIN 뒤
    - 테이블명 패턴: 대문자+언더스코어 조합 (ORDER_MASTER, USER_TB 등)
    - ORM 패턴: @Table(name="..."), @Entity, findBy...
    - JPA Repository 패턴: ...Repository, ...Dao
    
    Args:
        summary: LLM 분석 요약 텍스트
        
    Returns:
        추출된 테이블명 목록 (중복 제거)
    """
    if not summary:
        return []
    
    tables: Set[str] = set()
    
    # 패턴 1: SQL DML 키워드 뒤의 테이블명
    dml_patterns = [
        r'\bFROM\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)',
        r'\bINTO\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)',
        r'\bUPDATE\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)',
        r'\bDELETE\s+(?:FROM\s+)?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)',
        r'\bMERGE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)',
        r'\bJOIN\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)',
    ]
    
    for pattern in dml_patterns:
        matches = re.findall(pattern, summary, re.IGNORECASE)
        for match in matches:
            table_name = match.split('.')[-1].upper()
            if _is_valid_table_name(table_name):
                tables.add(table_name)
    
    # 패턴 2: 대문자 + 언더스코어 조합 (테이블명 가능성 높음)
    # 예: ORDER_MASTER, CUSTOMER_TB, USER_INFO
    table_pattern = r'\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b'
    matches = re.findall(table_pattern, summary)
    for match in matches:
        if _is_valid_table_name(match):
            tables.add(match)
    
    # 패턴 3: _TB, _TABLE 접미사
    suffix_pattern = r'\b([A-Za-z_][A-Za-z0-9_]*(?:_TB|_TABLE|_TBL))\b'
    matches = re.findall(suffix_pattern, summary, re.IGNORECASE)
    for match in matches:
        if _is_valid_table_name(match.upper()):
            tables.add(match.upper())
    
    # 패턴 4: JPA @Table 어노테이션
    jpa_table_pattern = r'@Table\s*\(\s*name\s*=\s*["\']([^"\']+)["\']'
    matches = re.findall(jpa_table_pattern, summary, re.IGNORECASE)
    for match in matches:
        tables.add(match.upper())
    
    # 패턴 5: 한글로 언급된 테이블명 패턴
    # 예: "ORDER_MASTER 테이블", "사용자(USER_TB) 테이블"
    korean_pattern = r'([A-Z][A-Z0-9_]+)\s*(?:테이블|TABLE)'
    matches = re.findall(korean_pattern, summary, re.IGNORECASE)
    for match in matches:
        if _is_valid_table_name(match.upper()):
            tables.add(match.upper())
    
    return sorted(list(tables))


def _is_valid_table_name(name: str) -> bool:
    """유효한 테이블명인지 검증"""
    if not name or len(name) < 3:
        return False
    if name.upper() in SQL_KEYWORDS:
        return False
    if name.upper() in ORM_KEYWORDS:
        return False
    # 숫자로만 구성된 경우 제외
    if name.isdigit():
        return False
    return True


def extract_columns_from_summary(summary: str, table_name: str = "") -> List[str]:
    """Summary 텍스트에서 컬럼명 추출
    
    Args:
        summary: LLM 분석 요약 텍스트
        table_name: 특정 테이블 컨텍스트 (선택)
        
    Returns:
        추출된 컬럼명 목록 (중복 제거)
    """
    if not summary:
        return []
    
    columns: Set[str] = set()
    
    # 패턴 1: table.column 형식
    if table_name:
        pattern = rf'\b{re.escape(table_name)}\.([A-Za-z_][A-Za-z0-9_]*)\b'
        matches = re.findall(pattern, summary, re.IGNORECASE)
        for match in matches:
            if match.upper() not in SQL_KEYWORDS:
                columns.add(match.upper())
    
    # 패턴 2: 일반적인 컬럼명 패턴 (snake_case)
    column_pattern = r'\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b'
    matches = re.findall(column_pattern, summary)
    for match in matches:
        if match.upper() not in SQL_KEYWORDS and len(match) > 2:
            columns.add(match.upper())
    
    # 패턴 3: 컬럼 접미사 패턴 (_ID, _CD, _NM, _DT, _YN 등)
    column_suffix_pattern = r'\b([A-Za-z][A-Za-z0-9_]*(?:_ID|_CD|_NM|_DT|_YN|_NO|_SEQ|_AMT|_QTY))\b'
    matches = re.findall(column_suffix_pattern, summary, re.IGNORECASE)
    for match in matches:
        columns.add(match.upper())
    
    return sorted(list(columns))


def extract_dml_type(summary: str) -> str:
    """Summary에서 DML 유형 추출 (언어 중립적)
    
    Args:
        summary: LLM 분석 요약 텍스트
        
    Returns:
        DML 유형 (SELECT, INSERT, UPDATE, DELETE, MERGE, UNKNOWN)
    """
    if not summary:
        return "UNKNOWN"
    
    summary_upper = summary.upper()
    
    # SQL DML 키워드 기반
    if "MERGE" in summary_upper:
        return "MERGE"
    elif "INSERT" in summary_upper or "저장" in summary or "입력" in summary:
        return "INSERT"
    elif "UPDATE" in summary_upper or "수정" in summary or "변경" in summary:
        return "UPDATE"
    elif "DELETE" in summary_upper or "삭제" in summary:
        return "DELETE"
    elif "SELECT" in summary_upper or "조회" in summary or "FETCH" in summary_upper:
        return "SELECT"
    
    # ORM/Repository 메서드 기반
    orm_patterns = {
        "INSERT": ["save(", "persist(", "insert(", "create("],
        "UPDATE": ["save(", "update(", "merge(", "modify("],
        "DELETE": ["delete(", "remove(", "deleteBy"],
        "SELECT": ["find(", "findBy", "findAll", "get(", "query(", "select("],
    }
    
    summary_lower = summary.lower()
    for dml_type, patterns in orm_patterns.items():
        for pattern in patterns:
            if pattern.lower() in summary_lower:
                return dml_type
    
    return "UNKNOWN"


def extract_entity_table_mapping(summary: str) -> List[Tuple[str, str]]:
    """엔티티-테이블 매핑 추출 (Java/Kotlin ORM용)
    
    Args:
        summary: LLM 분석 요약 텍스트
        
    Returns:
        [(entity_name, table_name), ...] 매핑 목록
    """
    mappings: List[Tuple[str, str]] = []
    
    # @Entity + @Table 패턴
    # 예: "Order 엔티티가 ORDER_MASTER 테이블에 매핑"
    entity_table_pattern = r'(\w+)\s*(?:엔티티|Entity).*?(\w+)\s*(?:테이블|TABLE)'
    matches = re.findall(entity_table_pattern, summary, re.IGNORECASE)
    for entity, table in matches:
        mappings.append((entity, table.upper()))
    
    # @Table(name="...") 패턴
    table_annotation_pattern = r'@Table\s*\(\s*name\s*=\s*["\']([^"\']+)["\']'
    class_pattern = r'class\s+(\w+)'
    
    table_matches = re.findall(table_annotation_pattern, summary)
    class_matches = re.findall(class_pattern, summary)
    
    if table_matches and class_matches:
        for table, entity in zip(table_matches, class_matches):
            mappings.append((entity, table.upper()))
    
    return mappings
