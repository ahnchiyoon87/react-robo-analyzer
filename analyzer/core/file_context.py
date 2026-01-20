"""파일 분석 컨텍스트

각 파일의 분석 상태와 데이터를 관리합니다.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class FileStatus(Enum):
    """파일 분석 상태"""
    PENDING = "pending"
    PH1_OK = "ph1_ok"      # Phase 1 (AST 생성) 성공
    PH1_FAIL = "ph1_fail"  # Phase 1 실패
    PH2_OK = "ph2_ok"      # Phase 2 (LLM 분석) 성공
    PH2_FAIL = "ph2_fail"  # Phase 2 실패
    COMPLETED = "completed"
    ERROR = "error"


@dataclass
class FileAnalysisContext:
    """파일 분석 컨텍스트
    
    각 파일의 분석 과정에서 필요한 데이터를 저장합니다.
    
    Attributes:
        directory: 파일이 위치한 상대 디렉토리
        file_name: 파일명
        ast_data: 파싱된 AST JSON 데이터
        source_lines: 소스 코드 라인 리스트
        status: 현재 분석 상태
        error_message: 오류 발생 시 메시지
        processor: AST 처리기 인스턴스 (Phase 1에서 생성)
    """
    directory: str
    file_name: str
    ast_data: Dict[str, Any] = field(default_factory=dict)
    source_lines: List[str] = field(default_factory=list)
    status: FileStatus = FileStatus.PENDING
    error_message: Optional[str] = None
    processor: Optional[Any] = None  # 순환 import 방지를 위해 Any 사용
    
    @property
    def full_path(self) -> str:
        """전체 경로 반환"""
        if self.directory:
            return f"{self.directory}/{self.file_name}"
        return self.file_name
    
    @property
    def is_ok(self) -> bool:
        """분석 성공 여부"""
        return self.status in (FileStatus.PH1_OK, FileStatus.PH2_OK, FileStatus.COMPLETED)
    
    @property
    def is_failed(self) -> bool:
        """분석 실패 여부"""
        return self.status in (FileStatus.PH1_FAIL, FileStatus.PH2_FAIL, FileStatus.ERROR)

