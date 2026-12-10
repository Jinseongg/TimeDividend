# ETF 구성종목 주간 점검

매주 금요일 장 마감 후 GitHub Actions 가 구성종목(PDF)을 저장하고, 직전 스냅샷과 비교해
`docs/index.html` 을 갱신합니다. GitHub Pages 로 공개(또는 비공개 저장소에서는 Pro 이상 플랜)하면 링크로 볼 수 있습니다.

## 설정
1. 새 저장소를 만들고 이 폴더 내용을 그대로 push
2. Settings > Pages > Build and deployment: Deploy from a branch, `main` / `/docs`
3. Settings > Actions > General > Workflow permissions: Read and write permissions
4. Settings > Secrets and variables > Actions > New repository secret 에 두 개 등록
   - `KRX_ID` : data.krx.co.kr 로그인 아이디
   - `KRX_PW` : 비밀번호
5. Actions 탭에서 `weekly-etf-watch` 를 Run workflow 로 한 번 실행

## ETF 추가/임계값
`etfs.json` 수정. `change_threshold` 는 비중 변화 기준(%p).

## KRX 수집이 실패할 때 (inbox 방식)
운용사 사이트에서 PDF 엑셀을 받아 `data/inbox/441800_20261210.xlsx` 처럼
`<티커>_<기준일YYYYMMDD>.csv|xlsx` 이름으로 올리면 push 즉시 반영됩니다.
컬럼명은 종목코드/종목명/수량(계약수)/금액/비중 등 흔한 이름을 자동 인식합니다.

## 디자인 미리보기
`pip install -r requirements.txt && python scripts/build.py --demo` → `preview.html`

## KRX 로그인 관련
- `pykrx` 1.2.9 이상은 환경변수 `KRX_ID`, `KRX_PW` 로 자동 로그인합니다. 코드나 저장소에 비밀번호를 적지 마세요.
- 로컬 실행: `.env.example` 을 `.env` 로 복사해 값을 채우면 됩니다 (`.gitignore` 에 포함됨).
- 네이버/카카오로 가입한 계정은 KRX 마이페이지 > 정보수정에서 아이디/비밀번호를 따로 설정해야 합니다.
- 로그인 오류 코드: `CD007` 비밀번호 오류 누적 잠금(재설정 필요), `CD010` 비밀번호 변경 필요, `CD011` 중복 로그인(다른 곳에서 로그아웃).
- 비밀번호가 틀린 채로 반복 실행하면 계정이 잠길 수 있으니, 실패하면 Secrets 를 먼저 고치세요.
