"""Offline ARGOS snapshot operator. This entry point has no in-place restore command."""
import argparse
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import argos_backup as backup
from app.argos_scope import open_scope


def main(argv=None):
    parser = argparse.ArgumentParser(description="앱 종료 후 기존 ARGOS 계좌를 백업하거나 별도 폴더에 복구합니다.")
    parser.add_argument("--db", type=Path, required=True, help="원래 앱의 모의 원장 기준 경로")
    parser.add_argument("--owner", default="local", help="사용자 별칭")
    parser.add_argument("--account", default="default", help="모의 계좌 별칭")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("create", help="수동 백업 생성 및 검증")
    actions.add_parser("list", help="백업 목록 표시")
    for action, help_text in (("verify", "백업 전체 무결성 검사"), ("recover", "새 폴더로 검증 복구"),
                              ("verify-stage", "복구 결과를 원래 프로필과 대조")):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("id", help="백업 목록의 64자리 ID")
        if action != "verify":
            command.add_argument("--into", type=Path, required=True, help="별도 복구 폴더")
            command.add_argument("--without-memory", action="store_true", help="기억·연구 작업 두 파일 제외")
    args = parser.parse_args(argv)
    try:
        scope = backup.profile(args.db, owner=args.owner, account=args.account)
        if args.action == "create":
            if open_scope(args.db, owner=args.owner, account=args.account, readonly=True) != scope:
                raise ValueError
            result = backup.create(scope)
        elif args.action == "list":
            result = backup.catalog(scope)
        elif args.action == "verify":
            result = backup.verify(scope, args.id)
        else:
            fn = backup.recover if args.action == "recover" else backup.verify_stage
            result = fn(scope, args.id, args.into, without_memory=args.without_memory)
        print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
        return 0
    except backup.BackupError as exc:
        print(str(exc), file=sys.stderr)
    except Exception:
        print("처리 실패 · 앱 종료, 경로, 별칭, 원장과 백업 상태를 확인하세요.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
