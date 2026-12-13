# 1주차 체크리스트 (11/25 ~ 12/1)

하루 목표는 작게. 끝나면 WORKLOG.md에 3줄 기록.

## Day 1 (수) — 환경 세팅
- [ ] Mac에 Python 3.11+ 확인: 터미널에서 `python3 --version`
- [ ] VS Code 설치 (+ Python 확장)
- [ ] fablink 폴더 열고 README의 "실행 방법" 따라 실행 → 로그 흐르는 것 확인
- [ ] `python host.py --sml` 로 SML 원문 보기 — 현장에서 보던 그 메시지!

## Day 2 (목, Thanksgiving) — 쉬어도 OK 🦃
- [ ] (선택) GitHub 계정 확인/생성

## Day 3 (금) — Git/GitHub
- [ ] `git init` → 첫 커밋 → GitHub에 public 저장소 `fablink` 올리기
- [ ] README 상단에 본인 LinkedIn 링크 추가

## Day 4 (토, 2시간) — 코드 읽기
- [ ] `config.py`: 알람 1개 추가해보기 (예: 1006 CHILLER_TEMP_HIGH)
- [ ] 다시 실행해서 새 알람이 Host 로그에 찍히는지 확인

## Day 5 (월) — 데이터 확인
- [ ] 10분 정도 돌린 뒤 DB 조회:
  `sqlite3 data/fablink.db "select name, count(*) from alarms where state='SET' group by name;"`
- [ ] 알람 SET~CLEAR 시간 차이 = 복구 시간 → 이게 4주차 MTTR 계산의 재료

## Day 6 (화) — 확장 아이디어 정리
- [ ] 2주차에 넣을 기능 3개 메모 (예: S2F41 Remote Command, 레시피 다운로드, 챔버 2개)
- [ ] LinkedIn에 "프로젝트 시작" 짧은 글 (선택)

## 막히면
에러 메시지를 그대로 Claude에게 붙여넣으세요.
