"""Print each planted campaign's steps and takeover point. Usage: python -m data.show_campaigns"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import yaml

from data.synthesize import CAMPAIGNS_YAML, OUT_DIR


def render(out_dir: Path = OUT_DIR) -> str:
    spec = yaml.safe_load(CAMPAIGNS_YAML.open())["campaigns"]
    steps: dict[str, list[dict]] = defaultdict(list)  # type: ignore[type-arg]
    for line in (out_dir / "events.jsonl").open():
        e = json.loads(line)
        if cid := e["truth"]["campaign_id"]:
            steps[cid].append(e)
    lines = []
    for c in spec:
        evs = steps[c["id"]]
        tp = next((e["event_id"] for e in evs if e["truth"]["is_takeover_point"]), "-")
        victims = sorted({e["user_id"] for e in evs})
        ret = f" returns_of={c['returns_of']}" if c.get("returns_of") else ""
        lines.append(f"\n== {c['id']} {c['type']}{ret} | victims={','.join(victims)} | takeover={tp}")
        for e in evs:
            p = e["payload"]
            what = p.get("kind") or p.get("action") or ("ok" if p.get("success") else "FAILED")
            amt = f" {p['amount']:.2f}" if "amount" in p else ""
            mark = "  <== TAKEOVER" if e["truth"]["is_takeover_point"] else ""
            lines.append(f"  {e['event_id']} d{e['day']} {e['ts'][11:19]} {e['user_id']} {e['type']:<7} "
                         f"{what}{amt} asn={e['asn']} {e['country']} {e['device_fp']}{mark}")
    return "\n".join(lines)


if __name__ == "__main__":
    print(render())
