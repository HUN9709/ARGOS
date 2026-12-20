"""Local offline export of complete observation runs. No account, ticker or endpoint inputs."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.argos_training_data import BAD, dataset
from tools.verify_intraday import existing_profile


def main(argv=None):
    parser = argparse.ArgumentParser(description="무주문 관찰의 상태·판단과 시세 사후 평가를 분리하여 내보냅니다.")
    parser.add_argument("--db", required=True, help="기존 앱의 모의 원장 기준 경로")
    parser.add_argument("--owner", default="local", help="사용자 별칭")
    parser.add_argument("--account", default="default", help="계좌 별칭")
    parser.add_argument("--run-id", required=True, help="완료한 시세·판단 실행 ID")
    parser.add_argument("--follow-up", action="append", default=[], help="5.3을 통과한 후속 실행 ID, 시간순 최대 8개")
    parser.add_argument("--inputs-only", action="store_true", help="판단 시점 입력만 추출")
    parser.add_argument("--output", type=Path, help="새 JSON 파일 경로. 생략 시 표준 출력")
    args = parser.parse_args(argv)
    try:
        profile = existing_profile(args.db, owner=args.owner, account=args.account)
        result = dataset(*profile, args.run_id, follow_up=args.follow_up)
        if args.inputs_only:
            result = dict(version=result["version"], run_id=result["run_id"], source=result["source"],
                          rows=[{k: row[k] for k in ("decision_id", "symbol", "occurred", "deadline",
                                                    "cutoff_seq", "state")} for row in result["rows"]])
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if args.output:
            if args.output.suffix.lower() != ".json":
                parser.exit(1, "새 .json 파일을 지정하세요.\n")
            with args.output.open("x", encoding="utf-8") as output:
                output.write(encoded + "\n")
        else:
            sys.stdout.reconfigure(encoding="utf-8")
            print(encoded)
    except FileExistsError:
        parser.exit(1, "출력 파일이 이미 존재합니다. 새 경로를 지정하세요.\n")
    except (OSError, sqlite3.Error, ValueError, TypeError, IndexError, KeyError):
        parser.exit(1, BAD + " 저장할 폴더와 접근 권한도 확인하세요.\n")


if __name__ == "__main__":
    main()
