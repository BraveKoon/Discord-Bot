#!/usr/bin/env python3
"""기존 json 데이터 파일을 Supabase 로 한 번에 옮기는 스크립트.

사용법 (봇 서버에서 쓰던 json 파일들을 한 폴더에 모아 두세요):
    python migrate_to_supabase.py --dir ./old_data --dry-run   # 옮길 내용만 미리 확인
    python migrate_to_supabase.py --dir ./old_data             # 실제로 옮기기
    python migrate_to_supabase.py --backup backup_xxx.json     # /백업 으로 받은 파일로 복원

- 대상 파일: stock_data.json, prob_roulette.json, alert_config.json, delete_log_config.json
  (없는 파일은 건너뛰어요)
- SUPABASE_URL / SUPABASE_KEY 는 .env 또는 환경변수에서 읽어요. (키는 화면에 출력하지 않아요)
- 같은 키의 행은 덮어쓰기(upsert)라서 여러 번 실행해도 안전해요. 삭제는 하지 않아요.
- DB에 이미 데이터가 있으면(봇이 이미 돌고 있는 경우) 실수로 덮어쓰지 않도록 멈춰요.
  정말 덮어쓰려면 --force 를 붙이세요.
"""
import argparse
import json
import os
import sys

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

import db


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="기존 json 데이터를 Supabase 로 이전")
    ap.add_argument("--dir", default=here, help="json 파일들이 있는 폴더 (기본: 이 스크립트 폴더)")
    ap.add_argument("--backup", help="/백업 명령어로 받은 JSON 파일 (지정하면 --dir 대신 이 파일을 읽어요)")
    ap.add_argument("--dry-run", action="store_true", help="DB에 쓰지 않고 옮길 내용만 보여줘요")
    ap.add_argument("--force", action="store_true", help="DB에 이미 데이터가 있어도 덮어써요")
    args = ap.parse_args()

    folder = os.path.abspath(args.dir)
    files = {
        "stock": os.path.join(folder, "stock_data.json"),
        "prob": os.path.join(folder, "prob_roulette.json"),
        "alert": os.path.join(folder, "alert_config.json"),
        "dlog": os.path.join(folder, "delete_log_config.json"),
    }
    store = db.Store(files=files)
    if args.backup:
        print(f"읽는 백업 파일: {args.backup}")
        with open(args.backup, encoding="utf-8") as f:
            store.load_bundle(json.load(f))
    else:
        print(f"읽는 폴더: {folder}")
        for key, path in files.items():
            print(f"  {os.path.basename(path)}: {'있음' if os.path.exists(path) else '없음(건너뜀)'}")
        store.load_local_files()
    rows = store.build_rows()
    print("\n옮길 행 수:")
    for table, items in rows.items():
        print(f"  {table}: {len(items)}")
    if all(len(v) == 0 for v in rows.values()):
        print("옮길 데이터가 없어요. 폴더 경로(--dir)를 확인하세요.")
        return 1
    if args.dry_run:
        print("\n(--dry-run) DB에는 아무것도 쓰지 않았어요.")
        return 0

    if store.local:
        print("SUPABASE_URL / SUPABASE_KEY 가 설정되지 않았어요. .env 를 확인하세요.")
        return 1
    try:
        existing = store.count_remote_rows()
    except Exception as e:
        print(f"Supabase 에 연결하지 못했어요. URL/키와 schema.sql 실행 여부를 확인하세요. ({type(e).__name__}: {str(e)[:200]})")
        return 1
    if not args.force and any(existing[t] for t in ("stock_guilds", "stock_players", "prob_roulette", "alert_config", "delete_log_config")):
        print("DB에 이미 데이터가 있어요. 덮어쓰기가 확실하면 --force 를 붙여 다시 실행하세요.")
        for t, n in existing.items():
            print(f"  {t}: {n}")
        return 1

    failed = store.push_all()
    if failed:
        print("\n일부 행을 옮기지 못했어요 (다시 실행하면 이어서 안전하게 옮겨요):")
        for t, n in failed.items():
            print(f"  {t}: {n}행 실패")
        return 1
    print("\n이전 완료! 이제 봇에 SUPABASE_URL / SUPABASE_KEY 를 설정하고 재시작하세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
