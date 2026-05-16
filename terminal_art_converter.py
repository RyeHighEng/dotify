#!/usr/bin/env python3
"""Convert images into Unicode Braille terminal art with optional ANSI color.

The converter is tuned for neon line-art splash screens by default: it keeps
bright, saturated pixels and renders them as high-resolution Braille cells.

Typical use:
    python terminal_art_converter.py input.png -o splash.ans --cols 80 --rows 40 \
        --plain splash.txt --shell-script splash.sh

Display:
    cat splash.ans
"""
from __future__ import annotations

import argparse
import colorsys
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np
from PIL import Image, ImageOps

# Unicode Braille dot bit positions. Each terminal character represents a 2x4
# pixel block, with the lower-left/lower-right dots encoded as dot 7 / dot 8.
BRAILLE_BITS: tuple[tuple[int, int], ...] = (
    (0x01, 0x08),  # row 0: dots 1, 4
    (0x02, 0x10),  # row 1: dots 2, 5
    (0x04, 0x20),  # row 2: dots 3, 6
    (0x40, 0x80),  # row 3: dots 7, 8
)

NAMED_PALETTES: dict[str, list[tuple[int, int, int]]] = {
    # Close to the palette used for the Mishell conversion.
    "neon": [
        (185, 74, 255),   # purple
        (0, 240, 255),    # cyan
        (55, 255, 135),   # green
        (255, 80, 230),   # magenta
    ],
    "terminal16": [
        (0, 0, 0), (128, 0, 0), (0, 128, 0), (128, 128, 0),
        (0, 0, 128), (128, 0, 128), (0, 128, 128), (192, 192, 192),
        (128, 128, 128), (255, 0, 0), (0, 255, 0), (255, 255, 0),
        (0, 0, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
    ],
    "mono": [(220, 220, 220)],
}


@dataclass(frozen=True)
class RenderOptions:
    cols: int | None = None
    rows: int | None = None
    fit: str = "contain"              # contain, cover, stretch
    background: tuple[int, int, int] = (0, 0, 0)
    mask_mode: str = "neon"           # neon, luminance, alpha
    min_channel: int = 52
    min_saturation: int = 18
    min_alpha: int = 8
    luminance_threshold: int = 70
    color_mode: str = "palette"       # palette, truecolor, none
    palette: tuple[tuple[int, int, int], ...] = tuple(NAMED_PALETTES["neon"])
    brightness: float = 1.0
    saturation: float = 1.0
    min_output_channel: int = 0
    trim: bool = False
    reset_each_line: bool = True


def parse_rgb(value: str) -> tuple[int, int, int]:
    """Parse '#RRGGBB', 'RRGGBB', or 'r,g,b' into an RGB tuple."""
    raw = value.strip()
    if raw.startswith("#"):
        raw = raw[1:]
    if "," in raw:
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) != 3:
            raise argparse.ArgumentTypeError(f"not an RGB triplet: {value!r}")
        try:
            rgb = tuple(int(p) for p in parts)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"not an RGB triplet: {value!r}") from exc
    else:
        if len(raw) != 6:
            raise argparse.ArgumentTypeError(f"not a hex color: {value!r}")
        try:
            rgb = tuple(int(raw[i : i + 2], 16) for i in (0, 2, 4))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"not a hex color: {value!r}") from exc
    if any(c < 0 or c > 255 for c in rgb):
        raise argparse.ArgumentTypeError(f"RGB values must be 0..255: {value!r}")
    return rgb  # type: ignore[return-value]


def parse_palette(value: str) -> tuple[tuple[int, int, int], ...]:
    """Parse a named palette or comma/space separated list of colors."""
    key = value.strip().lower()
    if key in NAMED_PALETTES:
        return tuple(NAMED_PALETTES[key])

    # Accept '#ff00ff,#00ffff,#00ff80'. We split only on whitespace/semicolons
    # first, then handle comma-separated hex colors. This avoids confusing r,g,b.
    normalized = value.replace(";", " ").strip()
    if "#" in normalized:
        chunks = [c for c in normalized.replace(",", " ").split() if c]
    else:
        chunks = [c for c in normalized.split() if c]
    if not chunks:
        raise argparse.ArgumentTypeError("palette cannot be empty")
    return tuple(parse_rgb(chunk) for chunk in chunks)


def ansi_fg(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"\x1b[38;2;{r};{g};{b}m"


def fit_image_to_dot_canvas(
    image: Image.Image,
    dot_size: tuple[int, int],
    fit: str,
    background: tuple[int, int, int],
) -> tuple[np.ndarray, np.ndarray]:
    """Return RGB and alpha arrays sized to the Braille dot canvas.

    The dot canvas is cols*2 by rows*4. With a typical monospace font, a Braille
    cell is roughly twice as tall as it is wide, so cols=80 and rows=40 displays
    approximately square instead of visually stretched.
    """
    w, h = dot_size
    img = image.convert("RGBA")
    if fit == "stretch":
        fitted = img.resize((w, h), Image.Resampling.LANCZOS)
    elif fit == "cover":
        fitted = ImageOps.fit(img, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    elif fit == "contain":
        contained = ImageOps.contain(img, (w, h), method=Image.Resampling.LANCZOS)
        fitted = Image.new("RGBA", (w, h), (*background, 0))
        x = (w - contained.width) // 2
        y = (h - contained.height) // 2
        fitted.alpha_composite(contained, (x, y))
    else:
        raise ValueError(f"unknown fit mode: {fit}")

    rgba = np.asarray(fitted, dtype=np.float32)
    alpha = rgba[:, :, 3]

    # Composite against the chosen background for color computations while
    # keeping alpha separate for thresholding.
    bg = np.array(background, dtype=np.float32)
    a = alpha[:, :, None] / 255.0
    rgb = rgba[:, :, :3] * a + bg[None, None, :] * (1.0 - a)
    return rgb, alpha


def build_mask(rgb: np.ndarray, alpha: np.ndarray, opts: RenderOptions) -> np.ndarray:
    max_channel = rgb.max(axis=2)
    min_channel = rgb.min(axis=2)
    saturation = max_channel - min_channel
    luminance = rgb[:, :, 0] * 0.2126 + rgb[:, :, 1] * 0.7152 + rgb[:, :, 2] * 0.0722

    if opts.mask_mode == "neon":
        min_saturation = 0 if is_grayscale(rgb, alpha, opts.min_alpha) else opts.min_saturation
        return (
            (alpha >= opts.min_alpha)
            & (max_channel >= opts.min_channel)
            & (saturation >= min_saturation)
        )
    if opts.mask_mode == "luminance":
        return (alpha >= opts.min_alpha) & (luminance >= opts.luminance_threshold)
    if opts.mask_mode == "alpha":
        return alpha >= opts.min_alpha
    raise ValueError(f"unknown mask mode: {opts.mask_mode}")


def is_grayscale(rgb: np.ndarray, alpha: np.ndarray, min_alpha: int) -> bool:
    visible = alpha >= min_alpha
    if not visible.any():
        return False
    channel_spread = rgb[visible].max(axis=1) - rgb[visible].min(axis=1)
    return bool(np.percentile(channel_spread, 95) < 8)


def nearest_palette_color(rgb: np.ndarray, palette: np.ndarray) -> tuple[int, int, int]:
    # Squared Euclidean distance in RGB. This is intentionally simple and fast;
    # for neon splash art it preserves the source palette well.
    distances = ((palette - rgb[None, :]) ** 2).sum(axis=1)
    return tuple(int(c) for c in palette[int(distances.argmin())])


def enhance_color(rgb: np.ndarray, opts: RenderOptions) -> tuple[int, int, int]:
    """Apply terminal-oriented color boosts while preserving hue."""
    r, g, b = (max(0.0, min(255.0, float(c))) / 255.0 for c in rgb)
    h, lightness, saturation = colorsys.rgb_to_hls(r, g, b)
    lightness = max(0.0, min(1.0, lightness * opts.brightness))
    saturation = max(0.0, min(1.0, saturation * opts.saturation))
    r, g, b = colorsys.hls_to_rgb(h, lightness, saturation)
    enhanced = np.array((r, g, b), dtype=np.float32) * 255.0

    max_channel = float(enhanced.max())
    if opts.min_output_channel and 0.0 < max_channel < opts.min_output_channel:
        enhanced *= opts.min_output_channel / max_channel

    return tuple(int(max(0, min(255, round(c)))) for c in enhanced)


def weighted_average_color(samples: np.ndarray) -> np.ndarray:
    # Brighter pixels get a little more say; this helps antialiased neon line art
    # retain the intended color rather than getting muddied by near-black edges.
    weights = np.maximum(samples.max(axis=1) - 35.0, 1.0)
    return (samples * weights[:, None]).sum(axis=0) / weights.sum()


def resolve_render_size(image: Image.Image, opts: RenderOptions) -> tuple[int, int]:
    width, height = image.size
    aspect = width / height

    if opts.cols is None and opts.rows is None:
        cols = shutil.get_terminal_size((80, 24)).columns
        rows = round(cols / (2 * aspect))
    elif opts.cols is None:
        rows = opts.rows
        cols = round(2 * rows * aspect)
    elif opts.rows is None:
        cols = opts.cols
        rows = round(cols / (2 * aspect))
    else:
        cols = opts.cols
        rows = opts.rows

    return max(1, cols), max(1, rows)


def render_image(image_path: Path | str, opts: RenderOptions) -> tuple[str, str]:
    """Render an image and return (ansi_text, plain_text)."""
    image = Image.open(image_path)
    cols, rows = resolve_render_size(image, opts)
    dot_w, dot_h = cols * 2, rows * 4
    rgb, alpha = fit_image_to_dot_canvas(image, (dot_w, dot_h), opts.fit, opts.background)
    mask = build_mask(rgb, alpha, opts)
    palette = np.asarray(opts.palette, dtype=np.float32)

    plain_lines: list[str] = []
    ansi_lines: list[str] = []

    for cell_y in range(rows):
        plain_chars: list[str] = []
        cell_colors: list[tuple[int, int, int] | None] = []

        for cell_x in range(cols):
            bits = 0
            samples: list[np.ndarray] = []
            for dy in range(4):
                for dx in range(2):
                    y = cell_y * 4 + dy
                    x = cell_x * 2 + dx
                    if mask[y, x]:
                        bits |= BRAILLE_BITS[dy][dx]
                        samples.append(rgb[y, x])

            if bits:
                char = chr(0x2800 + bits)
                sample_array = np.asarray(samples, dtype=np.float32)
                avg = weighted_average_color(sample_array)
                if opts.color_mode == "palette":
                    color = nearest_palette_color(np.asarray(enhance_color(avg, opts)), palette)
                elif opts.color_mode == "truecolor":
                    color = enhance_color(avg, opts)
                elif opts.color_mode == "none":
                    color = None
                else:
                    raise ValueError(f"unknown color mode: {opts.color_mode}")
            else:
                char = " "
                color = None

            plain_chars.append(char)
            cell_colors.append(color)

        plain_line = "".join(plain_chars)
        if opts.trim:
            trim_to = len(plain_line.rstrip(" "))
            plain_line = plain_line[:trim_to]
            cell_colors = cell_colors[:trim_to]
        plain_lines.append(plain_line)

        if opts.color_mode == "none":
            ansi_lines.append(plain_line)
            continue

        ansi_line_parts: list[str] = []
        current_color: tuple[int, int, int] | None = None
        for char, color in zip(plain_line, cell_colors):
            if char == " " or color is None:
                if current_color is not None:
                    ansi_line_parts.append("\x1b[0m")
                    current_color = None
                ansi_line_parts.append(" ")
            else:
                if color != current_color:
                    ansi_line_parts.append(ansi_fg(color))
                    current_color = color
                ansi_line_parts.append(char)
        if current_color is not None and opts.reset_each_line:
            ansi_line_parts.append("\x1b[0m")
        ansi_lines.append("".join(ansi_line_parts))

    plain_text = "\n".join(plain_lines) + "\n"
    ansi_text = "\n".join(ansi_lines)
    if opts.color_mode != "none":
        ansi_text += "\x1b[0m"
    ansi_text += "\n"
    return ansi_text, plain_text


def write_shell_script(path: Path, ansi_text: str) -> None:
    path.write_text(
        "#!/usr/bin/env bash\n"
        "# Generated by terminal_art_converter.py. Requires UTF-8 and ANSI color support.\n"
        "cat <<'BRAILLE_TERMINAL_ART_EOF'\n"
        + ansi_text
        + "BRAILLE_TERMINAL_ART_EOF\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | 0o111)


def positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from exc
    if n <= 0:
        raise argparse.ArgumentTypeError("value must be positive")
    return n


def bounded_byte(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from exc
    if n < 0 or n > 255:
        raise argparse.ArgumentTypeError("value must be 0..255")
    return n


def nonnegative_byte(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from exc
    if n < 0 or n > 255:
        raise argparse.ArgumentTypeError("value must be 0..255")
    return n


def positive_float(value: str) -> float:
    try:
        n = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from exc
    if n <= 0:
        raise argparse.ArgumentTypeError("value must be positive")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert images to Unicode Braille terminal art with optional ANSI color.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("image", type=Path, help="input image path")
    parser.add_argument("-o", "--output", type=Path, default=None, help="ANSI output path; stdout if omitted")
    parser.add_argument("--plain", type=Path, default=None, help="also write plain Unicode output without ANSI escapes")
    parser.add_argument("--shell-script", type=Path, default=None, help="also write a runnable shell script that prints the ANSI art")
    parser.add_argument("--cols", type=positive_int, default=None, help="terminal columns; auto-detected if omitted")
    parser.add_argument("--rows", type=positive_int, default=None, help="terminal rows; calculated from image aspect ratio if omitted")
    parser.add_argument("--fit", choices=("contain", "cover", "stretch"), default="contain", help="resize mode; contain/cover preserve aspect ratio")
    parser.add_argument("--background", type=parse_rgb, default=(0, 0, 0), help="background color as #RRGGBB or r,g,b")
    parser.add_argument("--mask-mode", choices=("neon", "luminance", "alpha"), default="neon", help="which pixels become Braille dots")
    parser.add_argument("--min-channel", type=bounded_byte, default=52, help="neon mode: minimum max RGB channel")
    parser.add_argument("--min-saturation", type=bounded_byte, default=18, help="neon mode: minimum RGB saturation")
    parser.add_argument("--min-alpha", type=bounded_byte, default=8, help="minimum alpha for all mask modes")
    parser.add_argument("--luminance-threshold", type=bounded_byte, default=70, help="luminance mode threshold")
    parser.add_argument("--color-mode", choices=("palette", "truecolor", "none"), default="palette", help="ANSI coloring strategy")
    parser.add_argument("--palette", type=parse_palette, default=tuple(NAMED_PALETTES["neon"]), help="named palette or list of hex colors; names: neon, terminal16, mono")
    parser.add_argument("--brightness", type=positive_float, default=1.0, help="multiply output color lightness")
    parser.add_argument("--saturation", type=positive_float, default=1.0, help="multiply output color saturation")
    parser.add_argument("--min-output-channel", type=nonnegative_byte, default=0, help="scale non-black output colors up to at least this max RGB channel")
    parser.add_argument("--trim", action="store_true", help="trim trailing blank cells on each line")
    parser.add_argument("--no-reset-each-line", action="store_true", help="do not emit ANSI reset at each line end")
    return parser


def options_from_args(args: argparse.Namespace) -> RenderOptions:
    return RenderOptions(
        cols=args.cols,
        rows=args.rows,
        fit=args.fit,
        background=args.background,
        mask_mode=args.mask_mode,
        min_channel=args.min_channel,
        min_saturation=args.min_saturation,
        min_alpha=args.min_alpha,
        luminance_threshold=args.luminance_threshold,
        color_mode=args.color_mode,
        palette=tuple(args.palette),
        brightness=args.brightness,
        saturation=args.saturation,
        min_output_channel=args.min_output_channel,
        trim=args.trim,
        reset_each_line=not args.no_reset_each_line,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    opts = options_from_args(args)

    try:
        ansi_text, plain_text = render_image(args.image, opts)
    except Exception as exc:  # noqa: BLE001 - CLI should produce a clear error.
        parser.exit(2, f"error: {exc}\n")

    if args.output:
        args.output.write_text(ansi_text, encoding="utf-8")
    else:
        sys.stdout.write(ansi_text)

    if args.plain:
        args.plain.write_text(plain_text, encoding="utf-8")

    if args.shell_script:
        write_shell_script(args.shell_script, ansi_text)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
