"""테이블 스키마 조회 도구 (ToolContext 기반)"""

from typing import Any, Dict, List, Optional
from analyzer.react.tools.context import ToolContext
from analyzer.react.tools.search_tool import get_table_schema


async def execute(
    context: ToolContext,
    table_names: List[str],
) -> str:
    """
    테이블 스키마를 조회합니다.
    
    Args:
        context: ToolContext
        table_names: 테이블명 리스트 (스키마 포함 가능: "schema.table")
    
    Returns:
        XML 형식의 결과
    """
    result_parts: List[str] = ["<tool_result>"]
    
    # 테이블명 제한
    table_name_limit = max(int(context.scaled(context.get_table_schema_table_name_limit)), 1)
    table_names = table_names[:table_name_limit]
    
    try:
        for raw_name in table_names:
            raw_text = str(raw_name or "").strip()
            if not raw_text:
                continue
            
            # 스키마와 테이블명 분리
            parts = raw_text.split(".", 1)
            if len(parts) == 2:
                schema_name, table_name = parts
            else:
                schema_name = None
                table_name = raw_text
            
            schema_info = await get_table_schema(
                context.neo4j_client,
                table_name,
                schema_name,
            )
            
            if not schema_info:
                result_parts.append(f"<warning>Table not found: {raw_text}</warning>")
                continue
            
            result_parts.append("<table>")
            result_parts.append(f"<schema>{schema_info.get('schema', '')}</schema>")
            result_parts.append(f"<name>{schema_info.get('name', '')}</name>")
            if schema_info.get('description'):
                result_parts.append(f"<description>{schema_info.get('description')}</description>")
            if schema_info.get('table_type'):
                result_parts.append(f"<table_type>{schema_info.get('table_type')}</table_type>")
            
            columns = schema_info.get('columns', [])
            if columns:
                result_parts.append("<columns>")
                for col in columns:
                    result_parts.append("<column>")
                    result_parts.append(f"<name>{col.get('name', '')}</name>")
                    if col.get('dtype'):
                        result_parts.append(f"<dtype>{col.get('dtype')}</dtype>")
                    if col.get('description'):
                        result_parts.append(f"<description>{col.get('description')}</description>")
                    result_parts.append(f"<nullable>{col.get('nullable', True)}</nullable>")
                    result_parts.append("</column>")
                result_parts.append("</columns>")
            
            result_parts.append("</table>")
    
    except Exception as e:
        result_parts.append(f"<error>{str(e)}</error>")
    
    result_parts.append("</tool_result>")
    return "\n".join(result_parts)

