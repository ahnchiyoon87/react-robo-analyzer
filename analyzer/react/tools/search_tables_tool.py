"""테이블 검색 도구 (ToolContext 기반)"""

from typing import Any, Dict, List
from analyzer.react.tools.context import ToolContext
from analyzer.react.tools.search_tool import search_tables
from clients.embedding_client import EmbeddingClient


async def execute(
    context: ToolContext,
    keywords: List[str],
) -> str:
    """
    키워드로 벡터 검색하여 관련 테이블을 찾습니다.
    
    Args:
        context: ToolContext
        keywords: 검색 키워드 리스트
    
    Returns:
        XML 형식의 결과
    """
    from openai import AsyncOpenAI
    from config.settings import settings
    
    result_parts: List[str] = ["<tool_result>"]
    
    try:
        # 키워드 제한
        keyword_limit = max(int(context.scaled(context.search_table_keyword_limit)), 1)
        keywords = keywords[:keyword_limit]
        
        # 임베딩 생성
        api_key = settings.llm.api_key
        if not api_key:
            result_parts.append("<error>OpenAI API key not configured</error>")
            result_parts.append("</tool_result>")
            return "\n".join(result_parts)
        
        openai_client = AsyncOpenAI(api_key=api_key)
        embedding_client = EmbeddingClient(openai_client)
        query_embeddings = await embedding_client.embed_batch(keywords)
        
        # 각 키워드에 대해 검색
        table_top_k = max(int(context.scaled(context.table_top_k)), 1)
        
        all_tables: Dict[str, Dict[str, Any]] = {}
        
        for keyword, embedding in zip(keywords, query_embeddings):
            tables = await search_tables(
                context.neo4j_client,
                embedding,
                limit=table_top_k * 2,
                min_score=0.5,
            )
            
            for table in tables:
                key = f"{table.get('schema', '')}.{table.get('name', '')}"
                if key not in all_tables:
                    all_tables[key] = table
        
        # 결과 정렬 및 제한
        sorted_tables = sorted(
            all_tables.values(),
            key=lambda t: t.get("score", 0),
            reverse=True
        )[:table_top_k]
        
        if not sorted_tables:
            result_parts.append("<message>No tables found</message>")
        else:
            result_parts.append("<related_tables>")
            for table in sorted_tables:
                result_parts.append("<table>")
                result_parts.append(f"<schema>{table.get('schema', '')}</schema>")
                result_parts.append(f"<name>{table.get('name', '')}</name>")
                if table.get('description'):
                    result_parts.append(f"<description>{table.get('description')}</description>")
                result_parts.append(f"<score>{table.get('score', 0)}</score>")
                result_parts.append("</table>")
            result_parts.append("</related_tables>")
    
    except Exception as e:
        result_parts.append(f"<error>{str(e)}</error>")
    
    result_parts.append("</tool_result>")
    return "\n".join(result_parts)

