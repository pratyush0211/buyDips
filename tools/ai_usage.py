"""Print what the AI features used each day (calls, failures, tokens, web searches), newest first.

    python tools/ai_usage.py [days]

Reads the database named by DATABASE_URL, the same one the site uses."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from buydips import db  # noqa: E402


def main(days: int = 14) -> None:
    rows = db.ai_usage_days(days)
    if not rows:
        print("No AI use recorded yet.")
        return
    print(f"{'day':<12}{'kind':<10}{'calls':>7}{'failed':>8}{'tokens in':>12}{'tokens out':>12}{'searches':>10}")
    for r in rows:
        print(f"{r['day']:<12}{r['kind']:<10}{r['calls']:>7}{r['failures']:>8}{r['tokens_in']:>12,}{r['tokens_out']:>12,}{r['searches']:>10}")
    tot = lambda k: sum(r[k] for r in rows)  # noqa: E731
    print(f"{'total':<22}{tot('calls'):>7}{tot('failures'):>8}{tot('tokens_in'):>12,}{tot('tokens_out'):>12,}{tot('searches'):>10}")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 14)
