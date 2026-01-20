"""React 프롬프트 로더"""

from pathlib import Path


def get_prompt_text(prompt_file_name: str) -> str:
    """프롬프트 파일을 읽어서 반환"""
    prompt_path = Path(__file__).resolve().parent / prompt_file_name
    return prompt_path.read_text(encoding="utf-8")

