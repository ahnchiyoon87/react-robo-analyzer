"""React LLM Factory

React Agent용 LLM 인스턴스를 생성합니다.
neo4j-text2sql의 llm_factory를 참고하되, robo-analyzer의 LLM 클라이언트를 사용.
"""

from dataclasses import dataclass
from typing import Any, Optional, Union

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI

from clients.llm_client import get_llm
from config.settings import settings


@dataclass(frozen=True)
class ReactLLMHandle:
    """React LLM 핸들"""
    llm: BaseChatModel
    cached_content_name: Optional[str] = None
    
    @property
    def uses_context_cache(self) -> bool:
        """컨텍스트 캐시 사용 여부"""
        return bool(self.cached_content_name)


def create_react_llm(
    *,
    purpose: str,
    thinking_level: str = "low",
    system_prompt: Optional[str] = None,
    allow_context_cache: bool = True,
    include_thoughts: bool = True,
) -> ReactLLMHandle:
    """
    React Agent용 LLM 인스턴스 생성
    
    Args:
        purpose: 용도 (로깅용)
        thinking_level: 생각 레벨 (low, medium, high) - 현재는 미사용
        system_prompt: 시스템 프롬프트
        allow_context_cache: 컨텍스트 캐시 허용 여부
        include_thoughts: 생각 포함 여부
    
    Returns:
        ReactLLMHandle
    """
    # robo-analyzer의 LLM 클라이언트 사용
    llm = get_llm()
    
    # 현재는 컨텍스트 캐시 미지원 (향후 Gemini 지원 시 추가)
    cached_content_name = None
    
    return ReactLLMHandle(
        llm=llm,
        cached_content_name=cached_content_name,
    )

