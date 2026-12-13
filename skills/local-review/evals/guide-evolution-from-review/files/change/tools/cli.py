import argparse
import json
import logging
import tempfile
from pathlib import Path

LOG = logging.getLogger(__name__)


def write_snapshot(payload: dict) -> str:
    tmp_path = tempfile.mktemp(suffix=".json")
    Path(tmp_path).write_text(json.dumps(payload), encoding="utf-8")
    LOG.info("wrote snapshot to %s", tmp_path)
    return tmp_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="snapshot")
    parser.add_argument("--json", action="store_true", help="Emit JSON result to stdout")
    args = parser.parse_args(argv)
    payload = {"status": "ok"}
    snap = write_snapshot(payload)
    result = {"status": "ok", "snapshot": snap}
    if args.json:
        print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
