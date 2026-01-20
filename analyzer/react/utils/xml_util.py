"""XML 유틸리티

LLM 응답의 XML을 파싱하고 복구하는 유틸리티 함수들.
neo4j-text2sql의 xml_util을 참고.
"""

import re
from typing import List, Pattern, Tuple


class XmlUtil:
    """XML 관련 유틸리티 함수 모음"""
    
    _CDATA_PATTERN: Pattern[str] = re.compile(r"<!\[CDATA\[.*?\]\]>", re.DOTALL)
    _AMP_PATTERN: Pattern[str] = re.compile(
        r"&(?!#\d+;|#x[0-9A-Fa-f]+;|[A-Za-z0-9_]+;)"
    )
    
    # 실제 요소 태그 감지 (<schema>, </schema>, <tag attr="...">)
    # SQL의 "< 3" 또는 "<="는 매칭하지 않음
    _ELEMENT_TAG_START_PATTERN: Pattern[str] = re.compile(r"<\s*/?\s*[A-Za-z_][A-Za-z0-9_.:-]*\b")
    
    @staticmethod
    def _split_preserving_cdata(xml_text: str) -> List[Tuple[bool, str]]:
        """
        CDATA 블록을 보존하면서 텍스트를 분할
        
        Returns:
            (is_cdata, chunk) 튜플 리스트
        """
        parts: List[Tuple[bool, str]] = []
        last_idx = 0
        for match in XmlUtil._CDATA_PATTERN.finditer(xml_text):
            if match.start() > last_idx:
                parts.append((False, xml_text[last_idx:match.start()]))
            parts.append((True, match.group(0)))
            last_idx = match.end()
        if last_idx < len(xml_text):
            parts.append((False, xml_text[last_idx:]))
        return parts
    
    @staticmethod
    def _escape_cdata_end_marker(text: str) -> str:
        """CDATA 내부의 ']]>'를 안전하게 처리"""
        if "]]>" not in text:
            return text
        return text.replace("]]>", "]]]]><![CDATA[>")
    
    @staticmethod
    def _wrap_tag_body_in_cdata(chunk: str, tag_name: str) -> str:
        """
        <tag>BODY</tag>의 BODY에 '<'가 포함되어 있으면 CDATA로 래핑
        
        LLM 출력에서 자유 텍스트 필드에 실수로 XML 마크업이 포함된 경우를 복구
        """
        if "<" not in chunk:
            return chunk
        
        pattern = re.compile(
            rf"<{re.escape(tag_name)}(?P<attrs>\s[^>]*)?>(?P<body>.*?)</{re.escape(tag_name)}>",
            re.DOTALL,
        )
        
        def repl(m: re.Match[str]) -> str:
            body = m.group("body") or ""
            if "<" not in body:
                return m.group(0)
            # 이미 CDATA로 래핑되어 있으면 건드리지 않음
            if "<![CDATA[" in body:
                return m.group(0)
            safe_body = XmlUtil._escape_cdata_end_marker(body)
            attrs = m.group("attrs") or ""
            return f"<{tag_name}{attrs}><![CDATA[{safe_body}]]></{tag_name}>"
        
        return pattern.sub(repl, chunk)
    
    @staticmethod
    def _wrap_parameters_text_only_in_cdata(chunk: str) -> str:
        """
        <parameters>TEXT</parameters>를 CDATA로 래핑 (자식 요소가 없을 때만)
        
        - <schema>, <table> 같은 자식 태그가 있으면 그대로 유지
        - '2 < 3' 같은 연산자로 사용된 '<'는 래핑
        """
        if "<parameters" not in chunk or "<" not in chunk:
            return chunk
        
        pattern = re.compile(r"<parameters(?P<attrs>\s[^>]*)?>(?P<body>.*?)</parameters>", re.DOTALL)
        
        def repl(m: re.Match[str]) -> str:
            body = m.group("body")
            # 이미 CDATA면 그대로
            if "<![CDATA[" in body:
                return m.group(0)
            # 위험한 '<'가 없으면 래핑 불필요
            if "<" not in body:
                return m.group(0)
            # 실제 자식 요소 태그가 있으면 래핑하지 않음
            if XmlUtil._ELEMENT_TAG_START_PATTERN.search(body):
                return m.group(0)
            safe_body = XmlUtil._escape_cdata_end_marker(body)
            attrs = m.group("attrs") or ""
            return f"<parameters{attrs}><![CDATA[{safe_body}]]></parameters>"
        
        return pattern.sub(repl, chunk)
    
    @staticmethod
    def repair_llm_xml_text(
        xml_text: str,
        *,
        text_tag_names: List[str],
        repair_parameters_text_only: bool = True,
    ) -> str:
        """
        LLM 출력의 XML을 최선을 다해 복구
        
        - 선택된 자유 텍스트 태그에 '<'가 포함되어 있으면 CDATA로 래핑
        - <parameters>는 자식 태그가 없을 때만 CDATA로 래핑
        - 기존 CDATA 블록은 절대 변경하지 않음
        """
        if not xml_text or "<" not in xml_text:
            return xml_text
        
        parts = XmlUtil._split_preserving_cdata(xml_text)
        repaired_chunks: List[str] = []
        for is_cdata, chunk in parts:
            if is_cdata:
                repaired_chunks.append(chunk)
                continue
            
            updated = chunk
            for tag in text_tag_names:
                updated = XmlUtil._wrap_tag_body_in_cdata(updated, tag)
            if repair_parameters_text_only:
                updated = XmlUtil._wrap_parameters_text_only_in_cdata(updated)
            repaired_chunks.append(updated)
        
        return "".join(repaired_chunks)
    
    @staticmethod
    def sanitize_xml_text(xml_text: str) -> str:
        """
        CDATA 섹션 외부의 bare 앰퍼샌드를 이스케이프하여 XML 파싱 실패 방지
        """
        if "&" not in xml_text:
            return xml_text
        
        sanitized_parts = []
        last_idx = 0
        
        for match in XmlUtil._CDATA_PATTERN.finditer(xml_text):
            unsafe_chunk = xml_text[last_idx:match.start()]
            sanitized_parts.append(XmlUtil._AMP_PATTERN.sub("&amp;", unsafe_chunk))
            sanitized_parts.append(match.group(0))
            last_idx = match.end()
        
        tail = xml_text[last_idx:]
        sanitized_parts.append(XmlUtil._AMP_PATTERN.sub("&amp;", tail))
        
        return "".join(sanitized_parts)

