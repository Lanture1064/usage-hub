"""Inspect or refresh reversible gateway matches. Raw events are never deleted."""
from __future__ import annotations

import argparse

from app import db
from app.accounting import gateway_matches, reconcile_gateway


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="refresh request matches used by usage totals")
    args = parser.parse_args()
    db.init_db()
    with db.connect() as conn:
        pairs = gateway_matches(conn)
        print(f"可唯一关联的 native / magpie 请求: {len(pairs)} 对")
        for native, gateway in pairs[:5]:
            print(f"  {native} -> {gateway}")
        if args.apply:
            count = reconcile_gateway(conn)
            print(f"已刷新 {count} 对关联；原始事件全部保留。")
        else:
            print("这是预演。加 --apply 刷新关联；不会删除原始事件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
