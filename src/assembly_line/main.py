import argparse
import sys

from assembly_line.orchestrator import run_pipeline


def _ensure_utf8_stdio() -> None:
    """Avoid UnicodeEncodeError on Windows cp1252 consoles."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assembly-line",
        description="AI Code Assembly Line — validate AI patches through Context, Patch, Test and Evidence gates.",
    )
    parser.add_argument("--project", required=True, help="Path to the target project root")
    parser.add_argument(
        "--file",
        default="",
        help="Relative path to the file to fix. If omitted, it is located automatically "
             "from --task with BM25 + vector search fused with SBFL.",
    )
    parser.add_argument("--task", required=True, help="Natural-language description of the fix task")
    parser.add_argument(
        "--llm-mode",
        default="auto",
        choices=["auto", "external-patch"],
        help="auto: generate patches with the configured LLM backend; external-patch: validate a patch file.",
    )
    parser.add_argument(
        "--patch-file",
        default="",
        help="Path to unified diff patch file used when --llm-mode external-patch.",
    )
    parser.add_argument(
        "--tests",
        nargs="+",
        default=None,
        help="Override pytest targets (relative to project root), e.g. tests/test_x.py",
    )
    parser.add_argument("--output", default="outputs", help="Directory to write evidence artefacts (default: outputs)")
    parser.add_argument(
        "--apply-source",
        action="store_true",
        help="If set, apply the final passing patch back to the real project source.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    args = build_parser().parse_args(argv)

    try:
        result = run_pipeline(
            project_root=args.project,
            target_file=args.file,
            task=args.task,
            output_dir=args.output,
            apply_to_source=args.apply_source,
            test_targets=args.tests,
            llm_mode=args.llm_mode,
            patch_file=args.patch_file,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    # 0 = all gates passed (and source applied when requested), 1 = needs developer review.
    return 0 if result["test_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
