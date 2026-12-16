"""테스트 전역 설정.

레이트 리밋(`/api/screen`·`/api/performance/track`)은 **IP별 분당 한도**인데, 단위 테스트는
한 프로세스·한 클라이언트(`testclient`)에서 수십 번을 연속으로 부른다 — 실제 사용자 동작과
다르므로 여기서 한도를 사실상 끈다. 리밋 동작 자체는 `tests/test_rate_limit.py`가 환경변수를
낮춰 직접 검증한다(그 테스트는 patch.dict로 자기 환경만 바꾼다).
"""

import os

os.environ.setdefault("SCREEN_RATE_PER_MIN", "100000")
os.environ.setdefault("TRACK_RATE_PER_MIN", "100000")
# 매뉴얼 AI 실행·종목 상세도 IP별 한도가 있다 — 단위 테스트는 한 클라이언트로 반복 호출하므로
# 여기서 사실상 끈다(리밋 동작 자체는 test_hardening.py가 환경변수를 낮춰 직접 검증한다).
os.environ.setdefault("RUN_RATE_PER_MIN", "100000")
os.environ.setdefault("STOCK_DETAIL_RATE_PER_MIN", "100000")
