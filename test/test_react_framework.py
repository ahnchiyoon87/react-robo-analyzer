"""React Framework 테스트

DB 의심노드 분석 및 테이블 관계 생성 테스트.
언어 중립적: SQL DML과 ORM 패턴 모두 테스트.
"""

import pytest
import pytest_asyncio
import sys
from pathlib import Path
from typing import List

# 프로젝트 경로 설정
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from store.db_suspect_store import DbSuspectStore, DbSuspectNode, db_suspect_store
from analyzer.react.tools.extract_tool import (
    extract_tables_from_summary,
    extract_columns_from_summary,
    extract_dml_type,
    extract_entity_table_mapping,
)
from analyzer.react.state import ReactState, ReactPhase, TableRelation


# ==================== DbSuspectStore 테스트 ====================

class TestDbSuspectStore:
    """DB 의심노드 저장소 테스트"""
    
    def setup_method(self):
        """테스트 전 저장소 초기화"""
        self.store = DbSuspectStore()
    
    def teardown_method(self):
        """테스트 후 정리"""
        self.store.clear()
    
    def test_add_node(self):
        """노드 추가 테스트"""
        node = DbSuspectNode(
            node_id="test-1",
            file_name="test.sql",
            start_line=10,
            end_line=20,
            node_type="SELECT",
            summary="ORDER_MASTER 테이블에서 주문 정보 조회",
        )
        
        node_id = self.store.add_node(node)
        assert node_id == "test-1"
        assert self.store.count() == 1
    
    def test_add_from_llm_result(self):
        """LLM 결과에서 노드 추가 테스트"""
        node_id = self.store.add_from_llm_result(
            file_name="order_service.sql",
            start_line=50,
            end_line=60,
            summary="ORDER_MASTER, ORDER_DETAIL 테이블 조인하여 주문 상세 조회",
            node_type="SELECT",
            calls=["get_order_status"],
        )
        
        assert node_id is not None
        node = self.store.get_node(node_id)
        assert node is not None
        assert node.file_name == "order_service.sql"
        assert "ORDER_MASTER" in node.summary
    
    def test_get_all_nodes(self):
        """전체 노드 조회 테스트"""
        self.store.add_from_llm_result(
            file_name="a.sql",
            start_line=1,
            end_line=10,
            summary="Test 1",
            node_type="SELECT",
        )
        self.store.add_from_llm_result(
            file_name="b.sql",
            start_line=1,
            end_line=10,
            summary="Test 2",
            node_type="INSERT",
        )
        
        nodes = self.store.get_all_nodes()
        assert len(nodes) == 2
    
    def test_update_tables(self):
        """테이블 정보 업데이트 테스트"""
        node_id = self.store.add_from_llm_result(
            file_name="test.sql",
            start_line=1,
            end_line=10,
            summary="Test",
            node_type="SELECT",
        )
        
        result = self.store.update_tables(node_id, ["ORDER_MASTER", "CUSTOMER"])
        assert result is True
        
        node = self.store.get_node(node_id)
        assert "ORDER_MASTER" in node.tables
        assert "CUSTOMER" in node.tables
    
    def test_get_stats(self):
        """통계 조회 테스트"""
        self.store.add_from_llm_result(
            file_name="a.sql",
            start_line=1,
            end_line=10,
            summary="Test 1",
            node_type="SELECT",
        )
        self.store.add_from_llm_result(
            file_name="a.sql",
            start_line=20,
            end_line=30,
            summary="Test 2",
            node_type="INSERT",
        )
        self.store.add_from_llm_result(
            file_name="b.sql",
            start_line=1,
            end_line=10,
            summary="Test 3",
            node_type="SELECT",
        )
        
        stats = self.store.get_stats()
        assert stats["total_nodes"] == 3
        assert stats["by_type"]["SELECT"] == 2
        assert stats["by_type"]["INSERT"] == 1
        assert stats["by_file"]["a.sql"] == 2
        assert stats["by_file"]["b.sql"] == 1


# ==================== Extract Tool 테스트 ====================

class TestExtractTool:
    """테이블/컬럼 추출 도구 테스트"""
    
    def test_extract_tables_from_sql_dml(self):
        """SQL DML 패턴에서 테이블 추출"""
        summary = "SELECT * FROM ORDER_MASTER WHERE status = 'ACTIVE'"
        tables = extract_tables_from_summary(summary)
        assert "ORDER_MASTER" in tables
    
    def test_extract_tables_from_join(self):
        """JOIN 문에서 테이블 추출"""
        summary = "ORDER_MASTER와 CUSTOMER 테이블을 JOIN하여 주문-고객 정보 조회"
        tables = extract_tables_from_summary(summary)
        assert "ORDER_MASTER" in tables
        assert "CUSTOMER" in tables
    
    def test_extract_tables_from_insert(self):
        """INSERT 문에서 테이블 추출"""
        summary = "INSERT INTO ORDER_DETAIL 테이블에 주문 상세 정보 저장"
        tables = extract_tables_from_summary(summary)
        assert "ORDER_DETAIL" in tables
    
    def test_extract_tables_from_update(self):
        """UPDATE 문에서 테이블 추출"""
        summary = "UPDATE ORDER_MASTER SET status = 'COMPLETED'"
        tables = extract_tables_from_summary(summary)
        assert "ORDER_MASTER" in tables
    
    def test_extract_tables_from_jpa_annotation(self):
        """JPA @Table 어노테이션에서 테이블 추출"""
        summary = "@Table(name=\"ORDER_MASTER\") 엔티티 매핑"
        tables = extract_tables_from_summary(summary)
        assert "ORDER_MASTER" in tables
    
    def test_extract_tables_from_korean_context(self):
        """한글 컨텍스트에서 테이블 추출"""
        summary = "ORDER_MASTER 테이블에서 주문 정보를 조회합니다"
        tables = extract_tables_from_summary(summary)
        assert "ORDER_MASTER" in tables
    
    def test_extract_columns_with_suffix(self):
        """컬럼 접미사 패턴 추출"""
        summary = "order_id, customer_nm, order_dt, status_cd 컬럼 조회"
        columns = extract_columns_from_summary(summary)
        assert "ORDER_ID" in columns or "order_id".upper() in columns
    
    def test_extract_dml_type_select(self):
        """SELECT DML 타입 추출"""
        summary = "SELECT * FROM ORDER_MASTER"
        dml_type = extract_dml_type(summary)
        assert dml_type == "SELECT"
    
    def test_extract_dml_type_insert(self):
        """INSERT DML 타입 추출"""
        summary = "INSERT INTO ORDER_DETAIL VALUES ..."
        dml_type = extract_dml_type(summary)
        assert dml_type == "INSERT"
    
    def test_extract_dml_type_korean(self):
        """한글 키워드로 DML 타입 추출"""
        summary = "주문 정보를 조회합니다"
        dml_type = extract_dml_type(summary)
        assert dml_type == "SELECT"
        
        summary = "주문 정보를 저장합니다"
        dml_type = extract_dml_type(summary)
        assert dml_type == "INSERT"
    
    def test_extract_dml_type_orm_pattern(self):
        """ORM 패턴으로 DML 타입 추출"""
        summary = "findByOrderId() 메서드로 주문 조회"
        dml_type = extract_dml_type(summary)
        assert dml_type == "SELECT"
        
        summary = "save() 메서드로 엔티티 저장"
        dml_type = extract_dml_type(summary)
        # save()는 INSERT 또는 UPDATE일 수 있음
        assert dml_type in ["INSERT", "UPDATE"]
    
    def test_extract_entity_table_mapping(self):
        """엔티티-테이블 매핑 추출"""
        summary = "Order 엔티티가 ORDER_MASTER 테이블에 매핑"
        mappings = extract_entity_table_mapping(summary)
        assert len(mappings) > 0
        assert ("Order", "ORDER_MASTER") in mappings


# ==================== ReactState 테스트 ====================

class TestReactState:
    """React 상태 관리 테스트"""
    
    def setup_method(self):
        """테스트 전 상태 초기화"""
        self.state = ReactState()
    
    def test_initial_state(self):
        """초기 상태 확인"""
        assert self.state.phase == ReactPhase.IDLE
        assert self.state.db_suspect_count == 0
        assert self.state.processed_count == 0
    
    def test_add_relation(self):
        """테이블 관계 추가"""
        relation = TableRelation(
            source_table="order_service.sql",
            target_table="ORDER_MASTER",
            relation_type="READS_FROM",
            confidence=0.9,
        )
        
        self.state.add_relation(relation)
        assert len(self.state.identified_relations) == 1
    
    def test_get_progress(self):
        """진행률 계산"""
        self.state.db_suspect_count = 10
        self.state.processed_count = 5
        
        progress = self.state.get_progress()
        assert progress == 0.5
    
    def test_reset(self):
        """상태 초기화"""
        self.state.db_suspect_count = 10
        self.state.processed_count = 5
        self.state.add_relation(TableRelation(
            source_table="test",
            target_table="TEST_TABLE",
            relation_type="READS_FROM",
        ))
        
        self.state.reset()
        
        assert self.state.phase == ReactPhase.IDLE
        assert self.state.db_suspect_count == 0
        assert len(self.state.identified_relations) == 0
    
    def test_to_dict(self):
        """딕셔너리 변환"""
        self.state.phase = ReactPhase.ANALYZING
        self.state.db_suspect_count = 10
        self.state.processed_count = 3
        
        result = self.state.to_dict()
        
        assert result["phase"] == "analyzing"
        assert result["db_suspect_count"] == 10
        assert result["progress"] == 0.3


# ==================== 통합 테스트 ====================

class TestReactFrameworkIntegration:
    """React Framework 통합 테스트 (모의 데이터 사용)"""
    
    def setup_method(self):
        """테스트 데이터 설정"""
        # 전역 저장소 초기화
        db_suspect_store.clear()
    
    def teardown_method(self):
        """정리"""
        db_suspect_store.clear()
    
    def test_full_flow_sql(self):
        """SQL 분석 전체 흐름 테스트"""
        # 1. DB 의심노드 추가 (Phase 2에서 수집된 것처럼)
        db_suspect_store.add_from_llm_result(
            file_name="order_service.sql",
            start_line=10,
            end_line=20,
            summary="ORDER_MASTER 테이블에서 주문 정보를 조회합니다. customer_id로 필터링.",
            node_type="SELECT",
        )
        db_suspect_store.add_from_llm_result(
            file_name="order_service.sql",
            start_line=30,
            end_line=40,
            summary="ORDER_DETAIL 테이블에 주문 상세 정보를 INSERT합니다.",
            node_type="INSERT",
        )
        
        assert db_suspect_store.count() == 2
        
        # 2. 각 노드에서 테이블 추출
        nodes = db_suspect_store.get_all_nodes()
        for node in nodes:
            tables = extract_tables_from_summary(node.summary)
            db_suspect_store.update_tables(node.node_id, tables)
        
        # 3. 추출된 테이블 확인
        nodes = db_suspect_store.get_all_nodes()
        all_tables = set()
        for node in nodes:
            all_tables.update(node.tables)
        
        assert "ORDER_MASTER" in all_tables
        assert "ORDER_DETAIL" in all_tables
    
    def test_full_flow_java(self):
        """Java/JPA 분석 전체 흐름 테스트"""
        # 1. DB 의심노드 추가 (ORM 패턴)
        db_suspect_store.add_from_llm_result(
            file_name="OrderRepository.java",
            start_line=15,
            end_line=18,
            summary="findByCustomerId() 메서드: @Query 어노테이션으로 ORDER_MASTER 테이블에서 조회",
            node_type="METHOD",
        )
        db_suspect_store.add_from_llm_result(
            file_name="OrderService.java",
            start_line=45,
            end_line=55,
            summary="save() 메서드로 Order 엔티티를 ORDER_MASTER 테이블에 저장",
            node_type="METHOD",
        )
        
        # 2. 테이블 추출
        nodes = db_suspect_store.get_all_nodes()
        for node in nodes:
            tables = extract_tables_from_summary(node.summary)
            db_suspect_store.update_tables(node.node_id, tables)
        
        # 3. DML 타입 추출
        for node in nodes:
            dml_type = extract_dml_type(node.summary)
            assert dml_type in ["SELECT", "INSERT", "UPDATE", "DELETE", "UNKNOWN"]
        
        # 4. 통계 확인
        stats = db_suspect_store.get_stats()
        assert stats["total_nodes"] == 2
        assert stats["by_file"]["OrderRepository.java"] == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

