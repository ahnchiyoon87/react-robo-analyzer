"""OpenAI 클라이언트 관리

OpenAI API 클라이언트 생성 및 관리.
"""

from typing import Optional
from openai import AsyncOpenAI, OpenAI
from config.settings import settings


class OpenAIClientWrapper:
    """OpenAI 클라이언트 래퍼
    
    동기/비동기 클라이언트를 관리합니다.
    """
    
    def __init__(self, api_key: Optional[str] = None):
        self._api_key = api_key or settings.llm.api_key
        self._sync_client: Optional[OpenAI] = None
        self._async_client: Optional[AsyncOpenAI] = None
    
    @property
    def api_key(self) -> str:
        if not self._api_key:
            raise ValueError("OpenAI API key is not set")
        return self._api_key
    
    def get_sync_client(self) -> OpenAI:
        """동기 클라이언트 반환"""
        if self._sync_client is None:
            self._sync_client = OpenAI(api_key=self.api_key)
        return self._sync_client
    
    def get_async_client(self) -> AsyncOpenAI:
        """비동기 클라이언트 반환"""
        if self._async_client is None:
            self._async_client = AsyncOpenAI(api_key=self.api_key)
        return self._async_client
    
    async def close(self) -> None:
        """클라이언트 종료"""
        if self._async_client:
            await self._async_client.close()
            self._async_client = None
        if self._sync_client:
            self._sync_client.close()
            self._sync_client = None


# 전역 인스턴스
_client_wrapper: Optional[OpenAIClientWrapper] = None


def get_openai_client(api_key: Optional[str] = None) -> OpenAIClientWrapper:
    """OpenAI 클라이언트 래퍼 가져오기
    
    Args:
        api_key: API 키 (선택, 없으면 설정 사용)
        
    Returns:
        OpenAIClientWrapper 인스턴스
    """
    global _client_wrapper
    
    if _client_wrapper is None or (api_key and api_key != _client_wrapper._api_key):
        _client_wrapper = OpenAIClientWrapper(api_key)
    
    return _client_wrapper

