"""React Agent 도구들

ReAct Agent가 사용하는 도구들을 정의합니다.
neo4j-text2sql 패턴 참고.
"""

from typing import Dict, Callable, Any

from analyzer.react.tools.search_tables_tool import execute as search_tables_execute
from analyzer.react.tools.get_table_schema_tool import execute as get_table_schema_execute
from analyzer.react.tools.extract_tables_tool import execute as extract_tables_execute
from analyzer.react.tools.search_related_nodes import execute as search_related_nodes_execute
from analyzer.react.tools.generate_cypher import execute as generate_cypher_execute


class ToolExecutionError(Exception):
    """도구 실행 중 발생한 예외"""


TOOL_HANDLERS: Dict[str, Callable] = {
    "extract_tables_from_summary": extract_tables_execute,
    "search_tables": search_tables_execute,
    "get_table_schema": get_table_schema_execute,
    "search_related_nodes": search_related_nodes_execute,
    "generate_cypher_query": generate_cypher_execute,
}


async def execute_tool(
    tool_name: str,
    context: Any,
    parameters: Dict[str, Any],
) -> str:
    """
    지정한 툴을 실행하고 XML 문자열 결과를 반환합니다.
    
    Args:
        tool_name: 도구명
        context: ToolContext
        parameters: 도구별 파라미터
    
    Returns:
        XML 형식의 결과
    """
    if tool_name not in TOOL_HANDLERS:
        raise ToolExecutionError(f"Unsupported tool: {tool_name}")
    
    handler = TOOL_HANDLERS[tool_name]
    
    try:
        # 도구별 파라미터 처리
        if tool_name == "extract_tables_from_summary":
            result = await handler(context)
        elif tool_name == "search_tables":
            keywords = parameters.get("keywords", [])
            if isinstance(keywords, str):
                # XML에서 파싱된 경우
                import ast
                try:
                    keywords = ast.literal_eval(keywords)
                except:
                    keywords = [keywords]
            result = await handler(context, keywords)
        elif tool_name == "get_table_schema":
            table_names = parameters.get("table_names", [])
            if isinstance(table_names, str):
                import ast
                try:
                    table_names = ast.literal_eval(table_names)
                except:
                    table_names = [table_names]
            result = await handler(context, table_names)
        elif tool_name == "search_related_nodes":
            table = parameters.get("table", "")
            schema = parameters.get("schema")
            relationship_type = parameters.get("relationship_type")
            result = await handler(context, table, schema, relationship_type)
        elif tool_name == "generate_cypher_query":
            relationships = parameters.get("relationships", [])
            if isinstance(relationships, str):
                # XML에서 파싱 필요
                relationships = []
            result = await handler(context, relationships)
        else:
            result = await handler(context, **parameters)
        
        return result
    except Exception as e:
        return f'<tool_result><error>{str(e)}</error></tool_result>'
