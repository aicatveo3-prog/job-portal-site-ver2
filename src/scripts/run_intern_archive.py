from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
SRC_DIR = Path(__file__).resolve().parent.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import config
from collector.intern_archive import run_intern_archive_collection


def _auto_git_push(matched_count: int, years: int = 5) -> None:
    if not config.AUTO_GIT_PUSH:
        return
    try:
        subprocess.run(
            ["git", "add", "-A", "docs/", "src/", "관리도구/"],
            cwd=str(config.ROOT_DIR),
            check=True,
            capture_output=True,
        )
        msg = f"data: update {years}-year youth intern archive ({datetime.now().strftime('%Y-%m-%d')}, {matched_count} items)"
        c = subprocess.run(
            ["git", "commit", "-m", msg],
            cwd=str(config.ROOT_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if c.returncode == 0:
            p = subprocess.run(
                ["git", "push", "origin", "main"],
                cwd=str(config.ROOT_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
            if p.returncode == 0:
                print("🚀 GitHub Pages 자동 배포 완료!")
            else:
                print(f"⚠️ git push 실패: {p.stderr[:180]}")
        else:
            print("ℹ️ 변경된 파일이 없어 git push를 건너뜁니다.")
    except Exception as e:
        print(f"⚠️ Git 자동 배포 중 오류: {e}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="수도권 장애인제한경쟁 청년체험형 인턴 5년치 DeepSeek 심층 수집기"
    )
    parser.add_argument("--years", type=int, default=5, help="수집 연수 (기본 5년)")
    parser.add_argument("--no-ai", action="store_true", help="AI 없이 규칙 기반으로만 수집")
    parser.add_argument("--no-push", action="store_true", help="GitHub 자동 푸시 생략")
    args = parser.parse_args()

    res = run_intern_archive_collection(years=args.years, use_ai=not args.no_ai)
    if not args.no_push:
        _auto_git_push(res.get("total_matched", 0), years=args.years)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
