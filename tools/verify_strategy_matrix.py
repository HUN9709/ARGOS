"""Check all synthetic shadow scenarios and optionally save an independent-account CSV."""
import argparse
import csv
from itertools import product
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from argos_diagnostics import verify
from argos_replay import _serialize
from app.argos_shadow import diagnose, providers, SEEDS, STAGES


def run():
    results = []
    fingerprints = set()
    with patch.object(providers, "fetch_once", side_effect=AssertionError("Unexpected provider call")):
        for scenario, period, seed in product(("normal","gap","delay"),("validation","test"),SEEDS):
            archive = diagnose(scenario=scenario, period=period, seed=seed)
            report = archive["report"]
            if (verify(_serialize(archive)) != report["run_id"] or report["external_calls"] != 0
                    or report["input_fingerprint"] in fingerprints):
                raise AssertionError("진단 재현 또는 입력 구분 실패")
            fingerprints.add(report["input_fingerprint"])
            for account in report["accounts"]:
                m, f, rows = account["metrics"], account["funnel"], account["opportunities"]
                counts = [f[name] for name in STAGES]
                if (f["candidates"]-f["filled"] != len(rows)
                        or len(rows) != sum(r["count"] for r in account["reasons"])
                        or counts != sorted(counts, reverse=True) or m["failures"] or m["ai_cost"]):
                    raise AssertionError((scenario,period,seed,account["id"]))
                missing = sum(row["net"] is None for row in rows)
                gains = sum((row["net"] or 0)>0 for row in rows)
                losses = sum((row["net"] or 0)<0 for row in rows)
                results.append([scenario, period, seed, account["id"], account["name"], m["profit"],
                                round(m["return_pct"],6), round(m["mdd_pct"],6), m["count"], m["fees"],
                                m["taxes"], *counts, gains, losses, len(rows)-gains-losses-missing, missing,
                                report["run_id"], report["input_fingerprint"]])
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv",type=Path,help="Create a new summary CSV without overwriting existing files.")
    args = parser.parse_args()
    rows = run()
    if args.csv:
        with args.csv.open("x",encoding="utf-8-sig",newline="") as target:
            writer = csv.writer(target)
            writer.writerow(["합성 시세","평가 구간","시드","계좌","전략","순손익(원)","순수익률(%)","최대 낙폭(%)",
                             "전체 체결","수수료(원)","매도세(원)","분석 대상","매수 후보","시세 준비","매수 제안",
                             "위험 승인","모의 주문 제출","매수 체결","미매수 가정 이익 건수","미매수 가정 손실 건수",
                             "미매수 가정 보합 건수","미매수 평가 불가 건수","실행 ID","입력 지문"])
            writer.writerows(rows)
    print("PASS",len({r[-1] for r in rows}),"experiments",len(rows),"accounts",
          sum(row[11] for row in rows),"observations",flush=True)
