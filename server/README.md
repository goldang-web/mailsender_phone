# 메일 발송 제어 서버

FastAPI 기반의 대시보드와 REST API를 제공하여 다중 디바이스 메일 발송을 중앙에서 제어합니다.

## 제공 기능
- 웹 대시보드: 디바이스별 설정 편집, 단일/전체 발송, 워커 상태 모니터링
- 치환 변수 관리: 원본 문자열과 인코딩 규칙을 조합해 자동으로 치환 문구를 생성
- 파일 관리: 도메인별 DB 파일 업로드·미리보기·삭제·Inject 트리거
- 디바이스 API: 등록, 하트비트, 작업 큐, 작업 결과 보고, 파일 다운로드
- 발송 및 Inject 기록을 위한 SQLite 스토리지 관리

## 실행 방법
```bash
uv venv .venv
source .venv/bin/activate
uv sync --inexact
uvicorn server.main:app --host 0.0.0.0 --port 8000
```

## 테스트

저장소 루트에서 실행합니다. 개발 의존성은 `uv.lock`으로 고정되며, 테스트 DB는 임시 폴더에 생성한 뒤 자동 삭제합니다.

```bash
uv run --inexact --project server pytest server/tests -q
```

## 주요 경로
- `main.py`: FastAPI 엔트리포인트 및 모든 엔드포인트 구현
- `templates/dashboard.html`: 대시보드 UI (Vanilla JS)
- `control.db`: 디바이스·작업·파일 메타데이터가 저장되는 SQLite DB
- `storage/devices/<device>/<domain>/`: 업로드된 DB 파일 저장소

## 브라우저 접속
서버가 실행 중이면 `http://<서버주소>:8000/` 에 접속하여 대시보드를 이용할 수 있습니다.

운영 데이터 경로를 분리하려면 `MAILSENDER_DATA_DIR` 환경 변수를 지정합니다. 지정하지 않으면 기존처럼 `server/` 아래의 DB와 storage를 사용합니다.
