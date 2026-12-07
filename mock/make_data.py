"""Generate the seeded retail dataset with planted, documented flaws.

Planted on purpose (say so in the demo):
  1. ~8% of orders have no region            -> null grouping key
  2. Store S07 appears twice in the store dim -> fan-out on [store manager]
  3. ~5% of orders are in USD, rest in INR    -> mixed units under one measure
  4. 6,000 orders                             -> row limit when grouped by order id
"""
import csv
import os
import random

HERE = os.path.dirname(os.path.abspath(__file__))
FACT = os.path.join(HERE, "data", "orders.csv")
DIM = os.path.join(HERE, "data", "stores.csv")


def build(seed=7, n=6000):
    rnd = random.Random(seed)
    os.makedirs(os.path.dirname(FACT), exist_ok=True)
    regions = ["North", "South", "East", "West"]
    with open(FACT, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["order_id", "year", "month", "region", "channel", "product",
                    "store_id", "currency", "revenue", "units"])
        for i in range(1, n + 1):
            region = "" if rnd.random() < 0.08 else rnd.choices(regions, [3, 2, 2, 4])[0]
            usd = rnd.random() < 0.05
            units = rnd.randint(1, 12)
            price = rnd.uniform(400, 4000)
            revenue = round(units * price / (83 if usd else 1), 2)
            w.writerow([f"O{i:05d}", rnd.choice([2024, 2025]), rnd.randint(1, 12), region,
                        "online" if rnd.random() < 0.6 else "store",
                        f"P{rnd.randint(1, 20):02d}", f"S{rnd.randint(1, 12):02d}",
                        "USD" if usd else "INR", revenue, units])
    managers = ["Asha", "Ravi", "Meena", "Kiran", "Farah", "Arjun", "Divya",
                "Sanjay", "Lakshmi", "Vikram", "Neha", "Imran"]
    with open(DIM, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["store_id", "store_manager"])
        for i, m in enumerate(managers, 1):
            w.writerow([f"S{i:02d}", m])
        w.writerow(["S07", "Divya (acting)"])  # planted duplicate key


if __name__ == "__main__":
    build()
    print("wrote", FACT, "and", DIM)
