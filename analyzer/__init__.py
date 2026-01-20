"""ROBO Analyzer 분석 모듈

소스 코드를 분석하여 Neo4j 그래프로 변환하는 핵심 모듈입니다.

주요 구성:
- core/: 통합 분석기 (언어 중립적)
- react/: React Framework (DB 의심노드 분석)
- pipeline_control: 파이프라인 제어
- lineage_analyzer: 데이터 리니지 분석

Note: 순환 참조 방지를 위해 직접 import는 하지 않습니다.
필요한 클래스는 각 모듈에서 직접 import하세요.

예시:
    from analyzer.core.unified_analyzer import UnifiedAnalyzer
    from analyzer.pipeline_control import pipeline_controller
"""

