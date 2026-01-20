"""클라이언트 패키지

외부 서비스 클라이언트 (Neo4j, OpenAI, LLM, Embedding 등)

Note: 순환 참조 방지를 위해 직접 import는 하지 않습니다.
필요한 클래스는 각 모듈에서 직접 import하세요.

예시:
    from clients.neo4j_client import Neo4jClient
    from clients.llm_client import get_llm
    from clients.embedding_client import EmbeddingClient
"""
