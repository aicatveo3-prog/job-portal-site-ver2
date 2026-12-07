@echo off
chcp 65001 >nul
set PYTHONDONTWRITEBYTECODE=1
cd /d "%~dp0.."
echo ==================================================================
echo  수도권 장애인제한경쟁 청년체험형 인턴 최근 5년치 심층 수집
echo  (잡알리오 5년치 1~12월 전체 + 첨부 공고문 + OpenCode DeepSeek 4.1)
echo ==================================================================
echo.
echo  * 최초 실행 시 약 30~50분 정도 소요될 수 있습니다.
echo  * 분석 결과는 캐시에 자동 저장되어 다음부터는 신규 공고만 빠르게 갱신됩니다.
echo.
python -B -u src\scripts\run_intern_archive.py --years 5
echo.
echo 완료되었습니다! 사이트를 열려면 아무 키나 누르세요.
pause >nul
start "" "%~dp0..\docs\index.html"
