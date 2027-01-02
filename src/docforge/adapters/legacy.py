"""Legacy md2docx and tex2docx orchestration.

The CLI and the new convert() entry point both call these functions, so the
historical command behavior stays on one implementation.
"""

from __future__ import annotations

import argparse
from pathlib import Path


def run_md2docx(args: argparse.Namespace, *, echo: bool = True) -> int:
    from ..markdown import parse_markdown, render_blocks_to_doc, convert_unicode_scripts_in_docx
    from ..markdown import reuse_unchanged_roundtrip_source
    from ..output import _detect_format, validate_output_path

    validate_output_path(args.output)
    if args.template is not None:
        _detect_format(args.template)
    if args.output.exists() and not args.force:
        raise FileExistsError(f"Output exists; pass --force to overwrite: {args.output}")
    if getattr(args, "captions", None) is None and any(
        getattr(args, name, None) for name in ("figure_manifest", "companion", "companion_prefix")
    ):
        raise ValueError("--figure-manifest, --companion and --companion-prefix require --captions")
    manifest_dir = getattr(args, "manifest_dir", None)
    sidecar_dir = getattr(args, "sidecar_dir", None)
    checksum_path = getattr(args, "checksum_path", None)
    if args.template is None:
        for flag, value in (
            ("--manifest-dir", manifest_dir),
            ("--sidecar-dir", sidecar_dir),
            ("--checksum-path", checksum_path),
        ):
            if value is not None:
                raise ValueError(f"{flag} requires --template")
    if args.roundtrip_manifest is not None:
        if reuse_unchanged_roundtrip_source(
            args.roundtrip_manifest, args.output, force=args.force, validate_format=True,
        ):
            _echo(echo, f"roundtrip exact source reused: {args.output}")
            return 0
        if not args.inputs:
            raise ValueError("Markdown inputs are required when the roundtrip bundle has changed")
    if not args.inputs and args.roundtrip_manifest is None:
        raise ValueError("md2docx requires Markdown inputs or --roundtrip-manifest")
    if args.template is not None:
        from ..markdown import assemble_markdown_template, write_assembly_sidecars

        if getattr(args, "standalone_style", "legacy") != "legacy":
            raise ValueError("--standalone-style requires a standalone conversion without --template")
        if args.metadata is None:
            raise ValueError("Template assembly requires --metadata")
        result = assemble_markdown_template(
            args.inputs,
            template_path=args.template,
            output=args.output,
            metadata_path=args.metadata,
            bibliography_path=args.bibliography,
            citation_base_path=args.citation_base,
            citation_format=args.citation_format,
            title=args.title or "",
            keep_comments=args.keep_comments,
            skip_images=args.skip_images,
            columns=args.columns,
            figure_span=args.figure_span,
            table_span=getattr(args, "table_span", "column"),
            table_grouping=getattr(args, "table_grouping", "auto"),
            font_family=args.font_family,
            east_asia_font=args.east_asia_font,
            style_profile=args.style_profile,
            require_author_info=getattr(args, "require_author_info", False),
            preserve_metadata_prototypes=getattr(args, "preserve_metadata_prototypes", False),
            preserve_caption_prototypes=getattr(args, "preserve_caption_prototypes", False),
            line_numbers=args.line_numbers,
            include_title=True,
            strip_level_one_headings=args.no_title,
            heading_before=args.heading_before,
            native_toc=args.native_toc,
            end_matter_placement=getattr(args, "end_matter_placement", "source"),
            inline_math=getattr(args, "inline_math", "runs"),
            table_notes=getattr(args, "table_notes", "legacy"),
            table_note_diagnostics=getattr(args, "table_note_diagnostics", "warn"),
            restart_heading_numbering=args.restart_heading_numbering,
            body_first_line_chars=args.body_first_line_chars,
            page_break_before_h1=args.page_break_before_h1,
            body_font_size=args.body_font_size,
            abstract_font_size=args.abstract_font_size,
            caption_font_size=args.caption_font_size,
            reference_font_size=args.reference_font_size,
            figure_sizes=getattr(args, "_figure_sizes", None),
            captions_path=getattr(args, "captions", None),
            caption_figures=getattr(args, "figure_manifest", ()),
            caption_companions=getattr(args, "companion", ()),
            companion_prefix=getattr(args, "companion_prefix", ""),
            companion_end_matter_placement=getattr(args, "companion_end_matter_placement", "source"),
            clean_core_comments=getattr(args, "_clean_core_comments", False),
            numbering_prefix=args.numbering_prefix,
            bibliography_scope=args.bibliography_scope,
            citation_numbering=args.citation_numbering,
            bibliography_profile=args.bibliography_profile,
            include_metadata_back_matter=not args.omit_metadata_back_matter,
            force=args.force,
        )
        manifest, checksum = write_assembly_sidecars(
            result,
            inputs=args.inputs,
            template_path=args.template,
            metadata_path=args.metadata,
            bibliography_path=args.bibliography,
            citation_base_path=args.citation_base,
            manifest_dir=manifest_dir,
            sidecar_dir=sidecar_dir,
            checksum_path=checksum_path,
            command=getattr(args, "_command_argv", ["docforge", "md2docx"]),
        )
        _echo(echo, result.output)
        _echo(echo, manifest)
        _echo(echo, checksum)
        return 0
    if (
        args.metadata is not None
        or args.bibliography is not None
        or args.citation_base is not None
        or getattr(args, "end_matter_placement", "source") != "source"
        or getattr(args, "inline_math", "runs") != "runs"
        or args.style_profile != "template"
        or getattr(args, "require_author_info", False)
        or getattr(args, "preserve_metadata_prototypes", False)
        or getattr(args, "preserve_caption_prototypes", False)
        or args.line_numbers != "template"
        or args.figure_span != "column"
        or getattr(args, "table_span", "column") != "column"
        or args.body_font_size is not None
        or args.abstract_font_size is not None
        or args.caption_font_size is not None
        or args.reference_font_size is not None
    ):
        raise ValueError("Metadata, bibliography, style, line-number, figure-span, table-span, and typography options require --template")
    caption_texts: list[str | None] = [None] * len(args.inputs)
    caption_record = None
    if getattr(args, "captions", None) is not None:
        sidecar_record = args.output.with_suffix(".captions-manifest.json")
        if sidecar_record.is_dir():
            raise ValueError("The caption manifest path is a directory")
        if sidecar_record.exists() and not args.force:
            raise FileExistsError(f"Output exists; pass --force to overwrite: {sidecar_record}")
        from ..captions import expand_captions

        caption_texts, caption_record = expand_captions(
            args.inputs, args.captions, numbering_prefix=args.numbering_prefix, figures=args.figure_manifest,
            companions=args.companion, companion_prefix=args.companion_prefix,
            companion_end_matter_placement=args.companion_end_matter_placement,
        )
    blocks = [
        block
        for path, caption_text in zip(args.inputs, caption_texts)
        for block in parse_markdown(
            path,
            text=caption_text,
            strip_comments=not args.keep_comments,
            table_notes=getattr(args, "table_notes", "legacy"),
            table_note_diagnostics=getattr(args, "table_note_diagnostics", "warn"),
        )
    ]
    if args.skip_images:
        blocks = [block for block in blocks if block.kind != "image"]
    if args.no_title:
        blocks = [
            block for block in blocks
            if not (block.kind == "heading" and block.level == 1)
        ]
    doc = render_blocks_to_doc(
        blocks,
        title=args.title,
        number_prefix=args.numbering_prefix,
        heading_before=args.heading_before,
        font_family=args.font_family,
        east_asia_font=args.east_asia_font,
        standalone_style=getattr(args, "standalone_style", "legacy"),
        table_grouping=getattr(args, "table_grouping", "auto"),
        figure_sizes=getattr(args, "_figure_sizes", None),
    )
    from ..publish import publish_file, staging_path

    # Save and post-process beside the destination, run the package checks,
    # and replace the destination only after they pass.
    staged = staging_path(args.output)
    try:
        doc.save(str(staged))
        convert_unicode_scripts_in_docx(staged)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    publish_file(staged, args.output, verify=_verify_standalone_docx, overwrite=args.force)
    if caption_record is not None:
        from ..captions import write_caption_manifest

        write_caption_manifest(args.output.with_suffix(".captions-manifest.json"), caption_record)
    _echo(echo, args.output)
    return 0


def _verify_standalone_docx(path: Path) -> None:
    """Lightweight structural checks for a standalone (template-less) DOCX."""

    from ..markdown import verify_hyperlink_relationships, verify_image_relationships, verify_navigation_headings
    from ..publish import verify_zip_package

    verify_zip_package(path)
    verify_navigation_headings(path)
    verify_image_relationships(path)
    verify_hyperlink_relationships(path)


def run_tex2docx(args: argparse.Namespace, *, echo: bool = True) -> int:
    from ..output import validate_output_path
    from ..tex import build_validated_docx, convert_files

    validate_output_path(args.output)
    if args.output.exists() and not args.force:
        raise FileExistsError(f"Output exists; pass --force to overwrite: {args.output}")
    source = tex2docx_rendered_source(args.main, args.si, args.target)

    def build(path: Path) -> None:
        convert_files(
            args.main,
            si_path=args.si,
            bib_path=args.bib,
            output=path,
            target=args.target,
            citation_prefix="S" if args.target == "si" else "",
            float_prefix="S" if args.target == "si" else "",
            figure_sizes=getattr(args, "_figure_sizes", None),
        )

    build_validated_docx(
        args.output,
        source,
        build,
        atomic=True,
        auxiliary_tex_path=args.si if args.target == "main" else args.main,
    )
    _echo(echo, args.output)
    return 0


def md2docx_citation_findings(document) -> tuple:
    """Citations that Markdown to DOCX without a template cannot resolve.

    The no-template ``md2docx`` renderer has no bibliography input, so it
    prints every citation token verbatim. Each distinct token is one
    ``citation.unresolved`` loss.
    """

    from .inlines import citation_source, iter_citations
    from .protocol import finding

    tokens: dict[str, None] = {}
    for block in document.walk():
        for node in iter_citations(block.inlines):
            tokens.setdefault(citation_source(node), None)
    return tuple(
        finding(
            "warning", "citation.unresolved",
            f"{token} is written as literal text because Markdown to DOCX without a template "
            "applies no bibliography",
            category="loss",
            token=token,
        )
        for token in tokens
    )


def tex2docx_rendered_source(main: Path, si: Path | None, target: str) -> Path:
    """The TeX file ``tex2docx`` renders: ``main``, or ``si`` for ``target="si"``."""

    source = main if target == "main" else si
    if source is None:
        raise ValueError("--target si requires --si")
    return Path(source)


def tex2docx_citation_findings(document, bib: Path | None) -> tuple:
    """Citation keys that ``tex2docx`` numbers but cannot list.

    ``document`` is the semantic read of the rendered file (see
    :func:`tex2docx_rendered_source`). ``tex2docx`` numbers every cited key.
    A key missing from ``bib`` (every key when no bibliography is given) gets
    a number with no reference entry. Each such key is one
    ``citation.unresolved`` loss.

    This holds for a supplement as well. ``run_tex2docx`` passes no inherited
    main-text numbers, so ``\\mainref`` in the supplement is numbered in the
    supplement's own ``S`` domain like ``\\cite`` and is listed only when its
    key is in ``bib``. Whether the main text cites the key does not matter.
    """

    from ..tex.bib import parse_bib
    from .protocol import finding

    entries = parse_bib(Path(bib)) if bib is not None else {}
    missing: dict[str, None] = {}
    for reference in document.references:
        if reference.kind == "citation" and reference.key not in entries:
            missing.setdefault(reference.key, None)
    reason = "is not in the bibliography" if bib is not None else "has no bibliography (pass bib)"
    return tuple(
        finding(
            "warning", "citation.unresolved",
            f"citation key {key} {reason}; tex2docx prints its number without a reference entry",
            category="loss",
            key=key,
        )
        for key in missing
    )


def _echo(enabled: bool, line: object) -> None:
    if enabled:
        print(line)


def md2docx_namespace(source: Path, output: Path, *, force: bool = False, title: str | None = None) -> argparse.Namespace:
    """Defaults that match ``docforge md2docx SOURCE -o OUTPUT`` without a template."""

    return argparse.Namespace(
        inputs=[Path(source)],
        output=Path(output),
        keep_comments=False,
        title=title,
        template=None,
        metadata=None,
        bibliography=None,
        citation_base=None,
        citation_format="template",
        columns="template",
        figure_span="column",
        table_span="column",
        table_grouping="auto",
        font_family=None,
        east_asia_font=None,
        body_font_size=None,
        abstract_font_size=None,
        caption_font_size=None,
        reference_font_size=None,
        style_profile="template",
        line_numbers="template",
        heading_before=None,
        end_matter_placement="source",
        inline_math="runs",
        table_notes="legacy",
        table_note_diagnostics="warn",
        native_toc=False,
        restart_heading_numbering=False,
        body_first_line_chars=None,
        page_break_before_h1=False,
        numbering_prefix="",
        bibliography_scope="auto",
        citation_numbering="first-citation",
        bibliography_profile="markdown",
        omit_metadata_back_matter=False,
        no_title=False,
        skip_images=False,
        force=force,
        roundtrip_manifest=None,
        manifest_dir=None,
        sidecar_dir=None,
        checksum_path=None,
        _command_argv=["docforge", "convert", str(source), str(output)],
    )


def tex2docx_namespace(
    main: Path,
    output: Path,
    *,
    si: Path | None = None,
    bib: Path | None = None,
    target: str = "main",
    force: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        main=Path(main),
        si=Path(si) if si else None,
        bib=Path(bib) if bib else None,
        target=target,
        output=Path(output),
        force=force,
    )


__all__ = [
    "md2docx_citation_findings", "md2docx_namespace", "run_md2docx", "run_tex2docx",
    "tex2docx_citation_findings", "tex2docx_namespace", "tex2docx_rendered_source",
]
