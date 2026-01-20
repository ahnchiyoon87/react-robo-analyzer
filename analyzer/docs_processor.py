"""비정형 문서 처리기

docs/ 폴더의 비정형 문서(텍스트, 마크다운 등)를 처리합니다.
- 청킹: 문서를 적절한 크기로 분할
- 벡터라이징: 각 청크를 임베딩 벡터로 변환
- 그래프 저장: Neo4j에 Document 노드로 저장

LLM 분석 Phase와 병렬로 실행됩니다.
"""

import os
import asyncio
import logging
from typing import List, Dict, Any, Optional, AsyncGenerator, Tuple
from dataclasses import dataclass, field

import aiofiles

from clients.neo4j_client import Neo4jClient
from clients.embedding_client import EmbeddingClient
from util.stream_utils import emit_message
from util.utility_tool import log_process, escape_for_cypher, calculate_code_token
from config.settings import settings


logger = logging.getLogger(__name__)


@dataclass
class DocumentChunk:
    """문서 청크"""
    chunk_id: str
    file_name: str
    file_path: str
    chunk_index: int
    content: str
    start_line: int
    end_line: int
    token_count: int
    vector: Optional[List[float]] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class DocsProcessor:
    """비정형 문서 처리기
    
    docs/ 폴더의 문서를 청킹, 벡터라이징, 그래프 저장합니다.
    """
    
    # 지원하는 파일 확장자
    SUPPORTED_EXTENSIONS = {
        '.txt', '.md', '.rst', '.adoc',  # 텍스트/마크다운
        '.sql', '.ddl',  # SQL 관련
        '.yaml', '.yml', '.json',  # 설정 파일
        '.xml', '.properties', '.conf',  # 기타 설정
    }
    
    # 청크 설정
    DEFAULT_CHUNK_SIZE = 500  # 토큰
    DEFAULT_CHUNK_OVERLAP = 50  # 토큰
    
    def __init__(
        self,
        client: Neo4jClient,
        embedding_client: Optional[EmbeddingClient] = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    ):
        self.client = client
        self.embedding_client = embedding_client
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self._lock = asyncio.Lock()
    
    async def process_docs_folder(
        self,
        docs_dir: str,
        api_key: Optional[str] = None,
    ) -> AsyncGenerator[bytes, None]:
        """docs 폴더 처리
        
        Args:
            docs_dir: docs 디렉토리 경로
            api_key: OpenAI API 키
            
        Yields:
            진행 상황 메시지
        """
        if not os.path.isdir(docs_dir):
            yield emit_message(f"   ℹ️ docs 디렉토리 없음: {docs_dir}")
            return
        
        # 지원하는 파일 목록 수집
        files = self._list_doc_files(docs_dir)
        
        if not files:
            yield emit_message("   ℹ️ 처리할 문서 파일이 없습니다")
            return
        
        yield emit_message(f"   📄 문서 파일 {len(files)}개 발견")
        
        # 임베딩 클라이언트 초기화
        if self.embedding_client is None and api_key:
            from openai import AsyncOpenAI
            openai_client = AsyncOpenAI(api_key=api_key)
            self.embedding_client = EmbeddingClient(openai_client)
        
        # 파일별 처리
        all_chunks: List[DocumentChunk] = []
        
        for idx, (rel_path, file_name) in enumerate(files, 1):
            file_path = os.path.join(docs_dir, rel_path, file_name) if rel_path else os.path.join(docs_dir, file_name)
            
            try:
                # 파일 청킹
                chunks = await self._chunk_file(file_path, rel_path, file_name)
                all_chunks.extend(chunks)
                
                yield emit_message(f"      [{idx}/{len(files)}] {file_name}: {len(chunks)}개 청크")
                
            except Exception as e:
                logger.warning(f"문서 처리 실패: {file_name} - {e}")
                yield emit_message(f"      [{idx}/{len(files)}] ⚠️ {file_name}: 처리 실패")
        
        if not all_chunks:
            yield emit_message("   ℹ️ 생성된 청크가 없습니다")
            return
        
        yield emit_message(f"   📦 총 {len(all_chunks)}개 청크 생성")
        
        # 벡터라이징
        if self.embedding_client:
            yield emit_message("   🔢 벡터라이징 중...")
            vectorized_count = await self._vectorize_chunks(all_chunks)
            yield emit_message(f"   ✅ {vectorized_count}개 청크 벡터화 완료")
        else:
            yield emit_message("   ⚠️ 임베딩 클라이언트 없음 - 벡터라이징 건너뜀")
        
        # Neo4j 저장
        yield emit_message("   💾 Neo4j 저장 중...")
        saved_count = await self._save_chunks_to_neo4j(all_chunks)
        yield emit_message(f"   ✅ {saved_count}개 Document 노드 저장 완료")
    
    def _list_doc_files(self, docs_dir: str) -> List[Tuple[str, str]]:
        """문서 파일 목록 조회
        
        Returns:
            [(rel_dir, filename), ...]
        """
        files = []
        
        for root, _, filenames in os.walk(docs_dir):
            for filename in filenames:
                ext = os.path.splitext(filename)[1].lower()
                if ext in self.SUPPORTED_EXTENSIONS:
                    rel_dir = os.path.relpath(root, docs_dir)
                    if rel_dir == '.':
                        rel_dir = ''
                    files.append((rel_dir, filename))
        
        return sorted(files)
    
    async def _chunk_file(
        self,
        file_path: str,
        rel_path: str,
        file_name: str,
    ) -> List[DocumentChunk]:
        """파일을 청크로 분할
        
        Args:
            file_path: 파일 전체 경로
            rel_path: 상대 경로
            file_name: 파일명
            
        Returns:
            청크 목록
        """
        async with aiofiles.open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = await f.read()
        
        lines = content.split('\n')
        chunks: List[DocumentChunk] = []
        
        current_chunk_lines: List[str] = []
        current_start_line = 1
        current_tokens = 0
        chunk_index = 0
        
        for line_num, line in enumerate(lines, 1):
            line_tokens = calculate_code_token(line)
            
            # 청크 크기 초과 시 새 청크 시작
            if current_tokens + line_tokens > self.chunk_size and current_chunk_lines:
                chunk_content = '\n'.join(current_chunk_lines)
                chunks.append(DocumentChunk(
                    chunk_id=f"{file_name}_{chunk_index}",
                    file_name=file_name,
                    file_path=os.path.join(rel_path, file_name) if rel_path else file_name,
                    chunk_index=chunk_index,
                    content=chunk_content,
                    start_line=current_start_line,
                    end_line=line_num - 1,
                    token_count=current_tokens,
                ))
                
                chunk_index += 1
                
                # 오버랩 처리: 마지막 몇 줄을 다음 청크에 포함
                overlap_lines = current_chunk_lines[-3:] if len(current_chunk_lines) > 3 else []
                current_chunk_lines = overlap_lines + [line]
                current_start_line = line_num - len(overlap_lines)
                current_tokens = sum(calculate_code_token(l) for l in current_chunk_lines)
            else:
                current_chunk_lines.append(line)
                current_tokens += line_tokens
        
        # 마지막 청크
        if current_chunk_lines:
            chunk_content = '\n'.join(current_chunk_lines)
            chunks.append(DocumentChunk(
                chunk_id=f"{file_name}_{chunk_index}",
                file_name=file_name,
                file_path=os.path.join(rel_path, file_name) if rel_path else file_name,
                chunk_index=chunk_index,
                content=chunk_content,
                start_line=current_start_line,
                end_line=len(lines),
                token_count=current_tokens,
            ))
        
        return chunks
    
    async def _vectorize_chunks(
        self,
        chunks: List[DocumentChunk],
        batch_size: int = 50,
    ) -> int:
        """청크 벡터라이징
        
        Args:
            chunks: 청크 목록
            batch_size: 배치 크기
            
        Returns:
            벡터화된 청크 수
        """
        if not self.embedding_client:
            return 0
        
        vectorized = 0
        
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i:i + batch_size]
            texts = [
                f"[{c.file_name}:{c.start_line}-{c.end_line}]\n{c.content}"
                for c in batch
            ]
            
            try:
                vectors = await self.embedding_client.embed_batch(texts)
                
                for chunk, vector in zip(batch, vectors):
                    if vector:
                        chunk.vector = vector
                        vectorized += 1
                        
            except Exception as e:
                logger.warning(f"벡터라이징 배치 실패: {e}")
        
        return vectorized
    
    async def _save_chunks_to_neo4j(
        self,
        chunks: List[DocumentChunk],
    ) -> int:
        """청크를 Neo4j에 저장
        
        Args:
            chunks: 청크 목록
            
        Returns:
            저장된 노드 수
        """
        if not chunks:
            return 0
        
        # UNWIND 배치 데이터 준비
        items = []
        for chunk in chunks:
            items.append({
                "chunk_id": chunk.chunk_id,
                "file_name": chunk.file_name,
                "file_path": chunk.file_path,
                "chunk_index": chunk.chunk_index,
                "content": escape_for_cypher(chunk.content[:2000]),  # 내용 길이 제한
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "token_count": chunk.token_count,
                "vector": chunk.vector or [],
            })
        
        query = """
            UNWIND $items AS item
            MERGE (d:Document {chunk_id: item.chunk_id})
            SET d.file_name = item.file_name,
                d.file_path = item.file_path,
                d.chunk_index = item.chunk_index,
                d.content = item.content,
                d.start_line = item.start_line,
                d.end_line = item.end_line,
                d.token_count = item.token_count,
                d.vector = item.vector
            RETURN count(d) AS saved
        """
        
        try:
            async with self._lock:
                result = await self.client.execute_with_params(query, {"items": items})
            
            return result[0]["saved"] if result else 0
            
        except Exception as e:
            logger.error(f"Neo4j 저장 실패: {e}")
            return 0
    
    async def search_documents(
        self,
        query_vector: List[float],
        limit: int = 5,
        min_score: float = 0.5,
    ) -> List[Dict[str, Any]]:
        """벡터 검색으로 문서 조회
        
        Args:
            query_vector: 검색 벡터
            limit: 결과 제한
            min_score: 최소 유사도 점수
            
        Returns:
            [{chunk_id, file_name, content, score}, ...]
        """
        query = f"""
            CALL db.index.vector.queryNodes('document_vector_index', {limit}, $vector)
            YIELD node, score
            WHERE score > {min_score}
            RETURN 
                node.chunk_id AS chunk_id,
                node.file_name AS file_name,
                node.file_path AS file_path,
                node.content AS content,
                node.start_line AS start_line,
                node.end_line AS end_line,
                score
            ORDER BY score DESC
        """
        
        try:
            results = await self.client.execute_with_params(query, {"vector": query_vector})
            return results or []
        except Exception as e:
            logger.debug(f"문서 벡터 검색 실패 (인덱스 미존재 가능): {e}")
            return []

