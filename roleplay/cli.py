"""Command line entry points for dataset building, verification and training previews."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .schema import DEFAULT_RAW_ROOT


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Traceable Paimon dialogue extraction and character-span training previews")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="extract a fresh dataset from a frozen snapshot")
    build.add_argument("--raw-root", type=Path, default=DEFAULT_RAW_ROOT)
    build.add_argument("--output-dir", type=Path, help="new output directory; defaults to roleplay/outputs/paimon/rNNN")
    verify = commands.add_parser("verify", help="check artifact hashes, references and source replay")
    verify.add_argument("dataset", type=Path)
    verify.add_argument("--raw-root", type=Path, help="source snapshot root; defaults to the build manifest")
    preview = commands.add_parser("preview", help="sample valid paths and preview Paimon-only supervision")
    preview.add_argument("dataset", type=Path)
    preview.add_argument("--raw-root", type=Path, help="source snapshot root; defaults to the build manifest")
    preview.add_argument("--mode", choices=("scene", "single-turn"), default="scene")
    preview.add_argument("--seed", type=int, default=0)
    preview.add_argument("--traveler", choices=("空", "荧"), default="空", help="consistent traveler condition across all sampled scenes")
    preview.add_argument("--context-turns", type=int, default=3, help="prior utterance groups for single-turn mode and chunk overlap")
    preview.add_argument("--max-chars", type=int, help="optional character budget, including system and speaker labels; never token count")
    preview.add_argument("--output-dir", type=Path, help="new output directory; defaults to roleplay/outputs/preview/rNNN")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            from .dataset import build_dataset
            result = build_dataset(args.raw_root, args.output_dir)
        elif args.command == "verify":
            from .verify import verify_dataset
            result = verify_dataset(args.dataset, raw_root=args.raw_root)
        else:
            from .preview import preview_dataset
            result = preview_dataset(args.dataset, raw_root=args.raw_root, mode=args.mode, seed=args.seed,
                                     context_turns=args.context_turns, max_chars=args.max_chars,
                                     output_dir=args.output_dir, traveler=args.traveler)
    except (ValueError, OSError, KeyError, TypeError, RecursionError) as error:
        print(f"roleplay: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
