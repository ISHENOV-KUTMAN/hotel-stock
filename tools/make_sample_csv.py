"""今日から7日分のサンプル予約CSV（samples/reservations_sample.csv）を作る。
使い方:  python tools/make_sample_csv.py   →  「予約CSV」ページからアップロード
"""
import csv
import os
import random
from datetime import date, timedelta

random.seed(1)
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "samples", "reservations_sample.csv")
os.makedirs(os.path.dirname(OUT), exist_ok=True)

AGES = ["20代", "30代", "40代", "50代", "60代"]
TYPES = ["個人", "団体"]

with open(OUT, "w", newline="", encoding="utf-8-sig") as f:
    w = csv.writer(f)
    w.writerow(["date", "guests", "age_group", "group_type"])
    for i in range(7):
        d = (date.today() + timedelta(days=i)).isoformat()
        for _ in range(random.randint(2, 3)):
            t = random.choice(TYPES)
            guests = random.randint(20, 45) if t == "団体" else random.randint(5, 25)
            w.writerow([d, guests, random.choice(AGES), t])
print("作成しました:", OUT)
