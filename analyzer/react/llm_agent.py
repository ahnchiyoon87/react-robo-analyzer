"""LLM 기반 React Agent

neo4j-text2sql의 React 프레임워크를 참고하여 구현.
DB 의심노드에서 정확한 테이블 정보를 추출합니다.
"""

import asyncio
import ast
import logging
import time
import traceback
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from analyzer.react.llm_factory import ReactLLMHandle, create_react_llm
from analyzer.react.prompts import get_prompt_text
from analyzer.react.state import ReactSessionState, ReactMetadata, MetadataParseError
from analyzer.react.tools import execute_tool, ToolExecutionError
from analyzer.react.tools.context import ToolContext
from analyzer.react.utils.xml_util import XmlUtil
from store.db_suspect_store import DbSuspectNode
from util.utility_tool import log_process


logger = logging.getLogger(__name__)


class ReactAgentError(Exception):
    """React Agent 일반 오류"""


class LLMResponseFormatError(ReactAgentError):
    """LLM이 잘못된 XML 반환"""


@dataclass
class ToolCall:
    """도구 호출 정보"""
    name: str
    raw_parameters_xml: str
    parsed_parameters: Dict[str, Any]


@dataclass
class Completeness:
    """작업 완성도 체크"""
    is_complete: bool
    missing_info: str
    confidence_level: str


@dataclass
class AgentStep:
    """에이전트 스텝"""
    iteration: int
    reasoning: str
    metadata_xml: str
    completeness: Completeness
    tool_call: ToolCall
    tool_result: Optional[str] = None
    llm_output: str = ""


@dataclass
class AgentOutcome:
    """에이전트 최종 결과"""
    status: str  # "completed", "error", "max_iterations"
    steps: List[AgentStep]
    final_result: Optional[Dict[str, Any]] = None
    metadata: ReactMetadata = None


def _new_react_run_id() -> str:
    """새 React 실행 ID 생성"""
    return f"react_{uuid.uuid4().hex[:8]}"


def _to_cdata(text: str) -> str:
    """텍스트를 CDATA로 변환"""
    if not text:
        return ""
    if "<" in text or "&" in text:
        return f"<![CDATA[{text}]]>"
    return text


def _extract_first_output_xml(text: str) -> Dict[str, Any]:
    """첫 번째 <output> 블록 추출"""
    start_tag = "<output"
    end_tag = "</output>"
    
    start_idx = text.find(start_tag)
    if start_idx == -1:
        return {"xml": text, "trimmed": False, "start": 0, "end": len(text)}
    
    # <output> 태그의 끝 찾기
    tag_end = text.find(">", start_idx)
    if tag_end == -1:
        return {"xml": text, "trimmed": False, "start": 0, "end": len(text)}
    
    # </output> 찾기
    end_idx = text.find(end_tag, tag_end)
    if end_idx == -1:
        return {"xml": text[start_idx:], "trimmed": start_idx > 0, "start": start_idx, "end": len(text)}
    
    end_idx += len(end_tag)
    return {
        "xml": text[start_idx:end_idx],
        "trimmed": start_idx > 0 or end_idx < len(text),
        "start": start_idx,
        "end": end_idx,
    }


class ReactAgent:
    """LLM 기반 React Agent (DB 의심노드 분석용)"""
    
    def __init__(self):
        self.prompt_text = get_prompt_text("react_prompt.xml")
        # Primary ReAct LLM
        self.llm_handle: ReactLLMHandle = create_react_llm(
            purpose="react",
            thinking_level="low",
            system_prompt=self.prompt_text,
            allow_context_cache=True,
            include_thoughts=True,
        )
        self._current_thinking_level: str = "low"
        # Reprint LLM (XML 복구용)
        self.reprint_llm_handle: ReactLLMHandle = create_react_llm(
            purpose="xml-reprint",
            thinking_level="low",
            system_prompt=None,
            allow_context_cache=False,
            include_thoughts=False,
        )
    
    def _build_input_xml(self, state: ReactSessionState) -> str:
        """입력 XML 빌드"""
        node = state.db_suspect_node
        parts = ["<input>"]
        parts.append("<db_suspect_node>")
        parts.append(f"<node_id>{node.node_id}</node_id>")
        parts.append(f"<file_name>{node.file_name}</file_name>")
        parts.append(f"<start_line>{node.start_line}</start_line>")
        parts.append(f"<end_line>{node.end_line}</end_line>")
        parts.append(f"<node_type>{node.node_type}</node_type>")
        parts.append(f"<summary><![CDATA[{node.summary}]]></summary>")
        if node.code:
            parts.append(f"<code><![CDATA[{node.code}]]></code>")
        parts.append(f"<schema>{node.schema or ''}</schema>")
        parts.append("</db_suspect_node>")
        
        parts.append(f"<remaining_tool_calls>{state.remaining_tool_calls}</remaining_tool_calls>")
        parts.append("<current_tool_result>")
        parts.append(state.current_tool_result or "<tool_result/>")
        parts.append("</current_tool_result>")
        
        parts.append("<previous_reasonings>")
        for entry in state.previous_reasonings:
            step_value = entry.get("step", "")
            reasoning_text = entry.get("reasoning", "")
            parts.append(
                f'<previous_reasoning previous_step="{step_value}"><![CDATA[{reasoning_text}]]></previous_reasoning>'
            )
        parts.append("</previous_reasonings>")
        
        parts.append(state.metadata.to_xml())
        parts.append("</input>")
        return "\n".join(parts)
    
    async def _call_llm(
        self,
        input_xml: str,
        *,
        react_run_id: Optional[str] = None,
        iteration: Optional[int] = None,
    ) -> str:
        """LLM 호출"""
        llm = self.llm_handle.llm
        use_cache = self.llm_handle.uses_context_cache
        
        messages = [HumanMessage(content=input_xml)]
        if not use_cache:
            messages.insert(0, SystemMessage(content=self.prompt_text))
        
        log_process(
            "REACT", "LLM",
            f"[{iteration}] LLM 호출 시작 (model={getattr(llm, 'model_name', getattr(llm, 'model', 'unknown'))})"
        )
        
        try:
            response = await llm.ainvoke(messages)
            content = self._extract_text_only(getattr(response, "content", None))
            log_process("REACT", "LLM", f"[{iteration}] LLM 호출 완료")
            return content
        except Exception as e:
            log_process("REACT", "LLM", f"[{iteration}] LLM 호출 실패: {e}", logging.ERROR, e)
            raise
    
    @staticmethod
    def _extract_text_only(content: Any) -> str:
        """텍스트만 추출"""
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, dict):
            if "text" in content:
                return str(content.get("text", ""))
            return ""
        if isinstance(content, list):
            out: List[str] = []
            for part in content:
                if isinstance(part, str):
                    out.append(part)
                elif isinstance(part, dict) and "text" in part:
                    out.append(str(part.get("text", "")))
            return "".join(out)
        return str(content)
    
    async def _call_llm_xml_reprint(
        self,
        raw_llm_text: str,
        *,
        react_run_id: Optional[str] = None,
        iteration: Optional[int] = None,
    ) -> str:
        """LLM에게 XML 재출력 요청"""
        system_prompt = (
            "You are a strict XML formatter.\n"
            "Return ONLY the corrected XML.\n"
            "- Single <output>...</output> document\n"
            "- No markdown fences\n"
            "- Use CDATA for special characters"
        )
        
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=f"Fix into valid XML:\n\n{raw_llm_text}"),
        ]
        
        response = await self.reprint_llm_handle.llm.ainvoke(messages)
        return self._extract_text_only(getattr(response, "content", None))
    
    def _parse_llm_response(
        self,
        response_text: str,
        iteration: int,
        *,
        react_run_id: Optional[str] = None,
    ) -> AgentStep:
        """LLM 응답 파싱"""
        cleaned = response_text.strip()
        start_idx = cleaned.find("<")
        if start_idx > 0:
            cleaned = cleaned[start_idx:]
        
        cleaned = XmlUtil.sanitize_xml_text(cleaned)
        extract_info = _extract_first_output_xml(cleaned)
        cleaned = str(extract_info.get("xml", cleaned))
        
        repaired = XmlUtil.repair_llm_xml_text(
            cleaned,
            text_tag_names=["reasoning", "missing_info"],
            repair_parameters_text_only=True,
        )
        if repaired != cleaned:
            log_process("REACT", "PARSE", f"[{iteration}] XML 복구 수행")
            cleaned = repaired
        
        try:
            root = self._parse_xml_with_recovery(cleaned, response_text)
            
            # 중첩된 <output> 언래핑
            if root.find("collected_metadata") is None:
                inner = root.find("output")
                if inner is not None:
                    root = inner
            
            reasoning = (root.findtext("reasoning") or "").strip()
            metadata_el = root.find("collected_metadata")
            if metadata_el is None:
                raise LLMResponseFormatError("Missing <collected_metadata> section")
            metadata_xml = ET.tostring(metadata_el, encoding="unicode")
            
            completeness_el = root.find("completeness_check")
            completeness = Completeness(
                is_complete=(completeness_el.findtext("is_complete") or "").lower() == "true" if completeness_el else False,
                missing_info=(completeness_el.findtext("missing_info") or "").strip() if completeness_el else "",
                confidence_level=(completeness_el.findtext("confidence_level") or "").strip() if completeness_el else "low",
            )
            
            tool_call_el = root.find("tool_call")
            if tool_call_el is None:
                raise LLMResponseFormatError("Missing <tool_call> section")
            
            tool_name = (tool_call_el.findtext("tool_name") or "").strip()
            parameters_el = tool_call_el.find("parameters")
            if not tool_name or parameters_el is None:
                raise LLMResponseFormatError("Invalid tool_call structure")
            
            raw_parameters_xml = ET.tostring(parameters_el, encoding="unicode")
            parsed_parameters = self._parse_tool_parameters(tool_name, parameters_el)
            
            return AgentStep(
                iteration=iteration,
                reasoning=reasoning,
                metadata_xml=metadata_xml,
                completeness=completeness,
                tool_call=ToolCall(
                    name=tool_name,
                    raw_parameters_xml=raw_parameters_xml,
                    parsed_parameters=parsed_parameters,
                ),
                llm_output=response_text,
            )
        except Exception as e:
            logger.error(f"LLM 응답 파싱 실패: {e}\n응답: {response_text[:500]}")
            raise LLMResponseFormatError(f"Failed to parse LLM response: {e}") from e
    
    def _parse_xml_with_recovery(self, xml_text: str, raw_response: str) -> ET.Element:
        """XML 파싱 (복구 포함)"""
        try:
            return ET.fromstring(xml_text)
        except ET.ParseError as exc:
            wrapped_xml = f"<output>{xml_text}</output>"
            try:
                return ET.fromstring(wrapped_xml)
            except ET.ParseError:
                raise LLMResponseFormatError(
                    f"Invalid XML from LLM: {exc}\nRaw: {raw_response[:500]}"
                ) from exc
    
    def _parse_tool_parameters(
        self,
        tool_name: str,
        parameters_el: ET.Element,
    ) -> Dict[str, Any]:
        """도구 파라미터 파싱"""
        if tool_name == "extract_tables_from_summary":
            return {}
        
        if tool_name == "search_tables":
            text = (parameters_el.text or "").strip()
            keywords = self._parse_list_literal(text)
            return {"keywords": keywords}
        
        if tool_name == "get_table_schema":
            text = (parameters_el.text or "").strip()
            table_names = self._parse_list_literal(text)
            return {"table_names": table_names}
        
        if tool_name == "search_related_nodes":
            table = (parameters_el.findtext("table") or "").strip()
            schema = (parameters_el.findtext("schema") or "").strip() or None
            relationship_type = (parameters_el.findtext("relationship_type") or "").strip() or None
            return {
                "table": table,
                "schema": schema,
                "relationship_type": relationship_type,
            }
        
        if tool_name == "generate_cypher_query":
            relationships_el = parameters_el.find("relationships")
            relationships = []
            if relationships_el is not None:
                for rel_el in relationships_el.findall("relationship"):
                    relationships.append({
                        "source": (rel_el.findtext("source") or "").strip(),
                        "target": (rel_el.findtext("target") or "").strip(),
                        "relation_type": (rel_el.findtext("relation_type") or "").strip(),
                        "target_schema": (rel_el.findtext("target_schema") or "").strip() or "public",
                        "confidence": float(rel_el.findtext("confidence") or "0.7"),
                    })
            return {"relationships": relationships}
        
        if tool_name == "submit_result":
            tables_el = parameters_el.find("tables")
            relationships_el = parameters_el.find("relationships")
            
            tables = []
            if tables_el is not None:
                for table_el in tables_el.findall("table"):
                    columns_text = (table_el.findtext("columns") or "").strip()
                    columns = self._parse_list_literal(columns_text) if columns_text else []
                    tables.append({
                        "name": (table_el.findtext("name") or "").strip(),
                        "schema": (table_el.findtext("schema") or "").strip(),
                        "columns": columns,
                    })
            
            relationships = []
            if relationships_el is not None:
                for rel_el in relationships_el.findall("relationship"):
                    relationships.append({
                        "source": (rel_el.findtext("source") or "").strip(),
                        "target": (rel_el.findtext("target") or "").strip(),
                        "type": (rel_el.findtext("type") or "").strip(),
                    })
            
            return {
                "tables": tables,
                "relationships": relationships,
            }
        
        raise LLMResponseFormatError(f"Unsupported tool: {tool_name}")
    
    @staticmethod
    def _parse_list_literal(literal_text: str) -> List[str]:
        """리스트 리터럴 파싱"""
        if not literal_text:
            return []
        try:
            parsed = ast.literal_eval(literal_text)
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
        except (ValueError, SyntaxError):
            pass
        return [literal_text] if literal_text else []
    
    async def run(
        self,
        state: ReactSessionState,
        tool_context: ToolContext,
        max_iterations: Optional[int] = None,
        react_run_id: Optional[str] = None,
    ) -> AgentOutcome:
        """
        ReAct 루프 실행
        
        Args:
            state: ReactSessionState
            tool_context: ToolContext
            max_iterations: 최대 이터레이션 수
            react_run_id: 실행 ID
        
        Returns:
            AgentOutcome
        """
        run_id = react_run_id or _new_react_run_id()
        steps: List[AgentStep] = []
        iteration_limit = max_iterations or (state.remaining_tool_calls + 10)
        
        log_process("REACT", "RUN", f"React Agent 시작 (run_id={run_id}, max_iterations={iteration_limit})")
        
        try:
            for _ in range(iteration_limit):
                if state.remaining_tool_calls <= 0:
                    raise ReactAgentError("No remaining tool calls")
                
                if max_iterations and len(steps) >= max_iterations:
                    break
                
                state.iteration += 1
                
                # Phase 1: THINKING - LLM 호출
                log_process("REACT", "THINKING", f"[{state.iteration}] 추론 시작")
                input_xml = self._build_input_xml(state)
                
                llm_response: Optional[str] = None
                try:
                    llm_response = await self._call_llm(
                        input_xml,
                        react_run_id=run_id,
                        iteration=state.iteration,
                    )
                except Exception as e:
                    log_process("REACT", "ERROR", f"[{state.iteration}] LLM 호출 실패: {e}", logging.ERROR, e)
                    raise ReactAgentError(f"LLM call failed: {e}") from e
                
                if llm_response is None:
                    raise ReactAgentError("LLM call did not return a response")
                
                # Phase 2: REASONING - 응답 파싱
                log_process("REACT", "REASONING", f"[{state.iteration}] 응답 파싱 시작")
                try:
                    parsed_step = self._parse_llm_response(
                        llm_response,
                        state.iteration,
                        react_run_id=run_id,
                    )
                except Exception as parse_exc:
                    # 파싱 실패 시 LLM에게 재출력 요청
                    log_process("REACT", "REPAIR", f"[{state.iteration}] XML 복구 시도")
                    try:
                        reprinted = await self._call_llm_xml_reprint(
                            llm_response,
                            react_run_id=run_id,
                            iteration=state.iteration,
                        )
                        parsed_step = self._parse_llm_response(
                            reprinted,
                            state.iteration,
                            react_run_id=run_id,
                        )
                    except Exception as repair_exc:
                        log_process("REACT", "ERROR", f"[{state.iteration}] XML 복구 실패: {repair_exc}", logging.ERROR, repair_exc)
                        raise ReactAgentError(f"Failed to parse and repair LLM response: {parse_exc}") from parse_exc
                
                # 메타데이터 업데이트
                try:
                    state.metadata.update_from_xml(parsed_step.metadata_xml)
                except MetadataParseError as exc:
                    raise ReactAgentError(str(exc)) from exc
                
                state.add_previous_reasoning(
                    step=parsed_step.iteration,
                    reasoning=parsed_step.reasoning,
                    limit=5,
                )
                
                step = parsed_step
                steps.append(step)
                tool_name = step.tool_call.name
                
                log_process("REACT", "TOOL", f"[{state.iteration}] 도구 선택: {tool_name}")
                
                # 종료 도구 처리
                if tool_name == "submit_result":
                    final_result = step.tool_call.parsed_parameters
                    outcome = AgentOutcome(
                        status="completed",
                        steps=steps,
                        final_result=final_result,
                        metadata=state.metadata,
                    )
                    log_process("REACT", "COMPLETE", f"[{state.iteration}] 결과 제출 완료")
                    return outcome
                
                # Phase 3: ACTING - 도구 실행
                log_process("REACT", "ACTING", f"[{state.iteration}] 도구 실행: {tool_name}")
                try:
                    tool_result = await execute_tool(
                        tool_name,
                        tool_context,
                        step.tool_call.parsed_parameters,
                    )
                except ToolExecutionError as e:
                    tool_result = f'<tool_result><error>{str(e)}</error></tool_result>'
                    log_process("REACT", "ERROR", f"[{state.iteration}] 도구 실행 실패: {e}", logging.ERROR, e)
                
                step.tool_result = tool_result
                state.current_tool_result = tool_result
                state.remaining_tool_calls -= 1
                
                # Phase 4: OBSERVING
                log_process("REACT", "OBSERVING", f"[{state.iteration}] 결과 관찰 완료")
            
            raise ReactAgentError("Iteration limit reached without completion")
        
        except ReactAgentError:
            raise
        except Exception as e:
            log_process("REACT", "ERROR", f"React Agent 실행 실패: {e}", logging.ERROR, e)
            return AgentOutcome(
                status="error",
                steps=steps,
                metadata=state.metadata,
            )

