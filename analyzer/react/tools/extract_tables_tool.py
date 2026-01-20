"""테이블 추출 도구 (ToolContext 기반)"""

from typing import List
from analyzer.react.tools.context import ToolContext
from analyzer.react.tools.extract_tool import extract_tables_from_summary


async def execute(
    context: ToolContext,
) -> str:
    """
    summary에서 테이블명을 추출합니다.
    
    Args:
        context: ToolContext
    
    Returns:
        XML 형식의 결과
    """
    result_parts: List[str] = ["<tool_result>"]
    
    try:
        summary = context.db_suspect_node.summary
        tables = extract_tables_from_summary(summary)
        
        if not tables:
            result_parts.append("<message>No tables extracted from summary</message>")
        else:
            result_parts.append("<extracted_tables>")
            for table in tables:
                result_parts.append(f"<table>{table}</table>")
            result_parts.append("</extracted_tables>")
    
    except Exception as e:
        result_parts.append(f"<error>{str(e)}</error>")
    
    result_parts.append("</tool_result>")
    return "\n".join(result_parts)

