"""Save the real instrument definitions (incl. OB5X weights) for the sim. Run in the cloud env:

    python dump_instruments.py        -> instruments.json; download it into the project root
"""
import json

from optibook.synchronous_client import Exchange


def main():
    ex = Exchange()
    ex.connect()
    out = {}
    for iid, inst in ex.get_instruments().items():
        d = {}
        for k, v in vars(inst).items():
            if hasattr(v, "name"):            # enums
                v = v.name
            elif hasattr(v, "strftime"):      # expiry
                v = v.strftime("%Y-%m-%d %H:%M:%S")
            elif hasattr(v, "__dict__"):      # PriceChangeLimit / PriceLimit
                v = vars(v)
            d[k] = v
        out[iid] = d
    with open("instruments.json", "w") as f:
        json.dump(out, f, indent=1, default=str)
    idx = [v for v in out.values() if v.get("index_constituents")]
    print(f"saved {len(out)} instruments; index constituents: {idx[0]['index_constituents'] if idx else 'none found'}")


if __name__ == "__main__":
    main()
