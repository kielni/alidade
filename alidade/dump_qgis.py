"""Parse a .qgs or .qgz file into layers/*.py and styles/*.xml."""

import argparse
import copy
import os
import re
import warnings
import zipfile
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel

from alidade.color import BLACK, DARK_GRAY, Color
from alidade.models import (
    Extent,
    Layer,
    Map,
    Renderer,
    Rule,
    RuleRenderer,
    SimpleFill,
    SimpleLine,
    SimpleMarker,
    SingleSymbol,
    SvgMarker,
    Symbol,
    SymbolLayer,
)

HERE = Path(__file__).parent  # alidade/

# ── XML helpers ───────────────────────────────────────────────────────────────


def _authid(el: ET.Element | None) -> str | None:
    """Return the authid text from a spatialrefsys element, or None."""
    if el is None:
        return None
    return el.findtext(".//authid") or None


def _resolve_source(raw: str, base_dir: Path) -> str:
    """Return source relative to HERE; leave URIs and absolute paths as-is."""
    if not (raw.startswith("./") or raw.startswith("../")):
        return raw
    geom_suffix = ""
    path_part = raw
    if "|" in raw:
        path_part, geom_suffix = raw.split("|", 1)
        geom_suffix = "|" + geom_suffix
    abs_path = (base_dir / path_part).resolve()
    return os.path.relpath(abs_path, HERE.resolve()) + geom_suffix


def _layer_type(ml: ET.Element) -> Literal["vector", "raster"]:
    """Return 'vector' or 'raster' from a maplayer element's type attribute."""
    t = ml.get("type", "vector")
    return "raster" if t == "raster" else "vector"


# ── Existing layer file helpers ───────────────────────────────────────────────


def _read_existing_layer_field(py_path: Path, field: str) -> str | None:
    """Extract a string field value from an existing layers/*.py file."""
    text = py_path.read_text()
    m = re.search(rf"\b{field}\s*=\s*([\"'])([^\"']+)\1", text)
    return m.group(2) if m else None


def _existing_layer_info(layers_dir: Path) -> dict[str, tuple[str, str]]:
    """Return {layer_name: (var_name, layer_id)} from existing layers/*.py files.

    var_name is the file stem (Python variable/import name).
    layer_id is the id= field stored in the file (may be a QGIS UUID).
    """
    result: dict[str, tuple[str, str]] = {}
    if not layers_dir.exists():
        return result
    for py_file in sorted(layers_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        var_name = py_file.stem
        existing_id = _read_existing_layer_field(py_file, "id")
        existing_name = _read_existing_layer_field(py_file, "name")
        if existing_id and existing_name:
            result[existing_name] = (var_name, existing_id)
    return result


# ── Human ID generation ───────────────────────────────────────────────────────

GEOM_SUFFIXES = {
    "Point": "_points",
    "MultiPoint": "_points",
    "LineString": "_lines",
    "MultiLineString": "_lines",
    "Polygon": "_polygons",
    "MultiPolygon": "_polygons",
}


def _human_id(layer_name: str, source: str, used: set[str]) -> str:
    """Derive a human-friendly layer ID from source path and layer name."""
    geom_suffix = ""
    path_part = source
    if "|" in source:
        path_part, geom_part = source.split("|", 1)
        params = dict(p.split("=", 1) for p in geom_part.split("&") if "=" in p)
        geom_suffix = GEOM_SUFFIXES.get(params.get("geometrytype", ""), "")

    if path_part.startswith("../") or path_part.startswith("./"):
        stem = Path(path_part).stem
        base = re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_")
    else:
        base = re.sub(r"[^a-z0-9]+", "_", layer_name.lower()).strip("_")

    candidate = base + geom_suffix
    if candidate not in used:
        return candidate
    i = 2
    while f"{candidate}_{i}" in used:
        i += 1
    return f"{candidate}_{i}"


# ── Style parsing ─────────────────────────────────────────────────────────────


def _opts(el: ET.Element) -> dict[str, str]:
    """Extract Option name/value pairs from an Option[@type='Map'] element."""
    result = {}
    for opt in el.findall("Option"):
        name = opt.get("name")
        value = opt.get("value")
        if name and value is not None:
            result[name] = value
    return result


def _parse_simple_fill(o: dict[str, str]) -> SimpleFill:
    return SimpleFill(
        color=Color.from_qgis(o.get("color", BLACK.qgis)),
        style=o.get("style", "solid"),
        outline_color=Color.from_qgis(o.get("outline_color", DARK_GRAY.qgis)),
        outline_style=o.get("outline_style", "solid"),
        outline_width=float(o.get("outline_width", "0.5")),
        outline_width_unit=o.get("outline_width_unit", "MM"),
        joinstyle=o.get("joinstyle", "bevel"),
        offset=o.get("offset", "0,0"),
    )


def _parse_simple_line(o: dict[str, str]) -> SimpleLine:
    return SimpleLine(
        line_color=Color.from_qgis(o.get("line_color", BLACK.qgis)),
        line_style=o.get("line_style", "solid"),
        line_width=float(o.get("line_width", "0.5")),
        line_width_unit=o.get("line_width_unit", "MM"),
        capstyle=o.get("capstyle", "square"),
        joinstyle=o.get("joinstyle", "bevel"),
        offset=o.get("offset", "0"),
    )


def _parse_svg_marker(o: dict[str, str]) -> SvgMarker:
    return SvgMarker(
        name=o.get("name", ""),
        size=float(o.get("size", "6")),
        size_unit=o.get("size_unit", "MM"),
        color=Color.from_qgis(o.get("color", BLACK.qgis)),
        outline_color=Color.from_qgis(o.get("outline_color", DARK_GRAY.qgis)),
        outline_width=float(o.get("outline_width", "0")),
        outline_width_unit=o.get("outline_width_unit", "MM"),
        angle=float(o.get("angle", "0")),
        offset=o.get("offset", "0,0"),
        offset_unit=o.get("offset_unit", "MM"),
    )


def _parse_simple_marker(o: dict[str, str]) -> SimpleMarker:
    return SimpleMarker(
        name=o.get("name", "circle"),
        size=float(o.get("size", "2")),
        size_unit=o.get("size_unit", "MM"),
        color=Color.from_qgis(o.get("color", BLACK.qgis)),
        outline_color=Color.from_qgis(o.get("outline_color", DARK_GRAY.qgis)),
        outline_width=float(o.get("outline_width", "0")),
        outline_width_unit=o.get("outline_width_unit", "MM"),
        angle=float(o.get("angle", "0")),
        offset=o.get("offset", "0,0"),
        offset_unit=o.get("offset_unit", "MM"),
        joinstyle=o.get("joinstyle", "bevel"),
    )


SYMBOL_LAYER_PARSERS: dict[str, Callable[[dict[str, str]], SymbolLayer]] = {
    "SimpleFill": _parse_simple_fill,
    "SimpleLine": _parse_simple_line,
    "SvgMarker": _parse_svg_marker,
    "SimpleMarker": _parse_simple_marker,
}


def _parse_symbol_layer(layer_el: ET.Element) -> SymbolLayer | None:
    """Parse a <layer> element into a SymbolLayer model, or None if unrecognized."""
    kind = layer_el.get("class")
    opts_el = layer_el.find("Option[@type='Map']")
    if opts_el is None:
        return None
    parser = SYMBOL_LAYER_PARSERS.get(kind or "")
    if parser is None:
        return None
    return parser(_opts(opts_el))


def _parse_symbol(symbol_el: ET.Element) -> Symbol | None:
    """Parse a <symbol> element into a Symbol model, or None if type is unsupported."""
    symbol_type = symbol_el.get("type")
    if symbol_type not in ("fill", "line", "marker"):
        return None
    alpha = float(symbol_el.get("alpha", "1"))
    layers = [
        symbol_layer
        for layer_el in symbol_el.findall("layer")
        if (symbol_layer := _parse_symbol_layer(layer_el)) is not None
    ]
    if not layers:
        return None
    return Symbol(
        type=cast(Literal["fill", "line", "marker"], symbol_type),
        alpha=alpha,
        layers=layers,
    )


def _parse_single_symbol_renderer(renderer_el: ET.Element) -> SingleSymbol | None:
    symbols_el = renderer_el.find("symbols")
    if symbols_el is None:
        return None
    symbol_el = symbols_el.find("symbol")
    if symbol_el is None:
        return None
    symbol = _parse_symbol(symbol_el)
    return SingleSymbol(symbol=symbol) if symbol else None


def _parse_rule_renderer(renderer_el: ET.Element) -> RuleRenderer | None:
    rules_el = renderer_el.find("rules")
    if rules_el is None:
        return None
    rules = [
        Rule(
            key=r.get("key", ""),
            label=r.get("label", ""),
            filter=r.get("filter", ""),
            symbol_index=int(r.get("symbol", "0")),
            active=r.get("checkstate", "1") != "0",
        )
        for r in rules_el.findall("rule")
        if r.get("symbol") is not None
    ]
    symbols_el = renderer_el.find("symbols")
    symbols: list[Symbol] = []
    if symbols_el is not None:
        for symbol_el in sorted(
            symbols_el.findall("symbol"),
            key=lambda e: int(e.get("name", "0")),
        ):
            symbol = _parse_symbol(symbol_el)
            if symbol:
                symbols.append(symbol)
    return RuleRenderer(
        rules_key=rules_el.get("key", ""),
        rules=rules,
        symbols=symbols,
    )


# ── Dispatch tables (importable by test_completeness) ─────────────────────────
# Only singleSymbol and RuleRenderer are round-trippable; the other types are
# intentionally absent from dump output (no write-back for raster renderers or
# graduated symbolisation read from .qgs).

RENDERER_GENERATORS: dict[type, Callable[[ET.Element], Renderer | None]] = {
    SingleSymbol: _parse_single_symbol_renderer,
    RuleRenderer: _parse_rule_renderer,
    # GraduatedRenderer: intentionally excluded — dump_qgis does not emit it
    # PalettedRenderer: intentionally excluded — raster-only, no dump support
    # MultibandColorRenderer: intentionally excluded — raster-only, no dump support
}

# String-keyed routing for _parse_renderer (QGIS XML uses string type tags).
RENDERER_PARSERS: dict[str, Callable[[ET.Element], Renderer | None]] = {
    "singleSymbol": _parse_single_symbol_renderer,
    "RuleRenderer": _parse_rule_renderer,
}


def _parse_renderer(maplayer_el: ET.Element) -> Renderer | None:
    """Parse a <renderer-v2> element into a Renderer model, or None if unsupported."""
    renderer_el = maplayer_el.find("renderer-v2")
    if renderer_el is None:
        return None
    renderer_type = renderer_el.get("type", "")
    parser = RENDERER_PARSERS.get(renderer_type)
    if parser is None:
        warnings.warn(f"Skipping unknown renderer type {renderer_type!r}")
        return None
    return parser(renderer_el)


# ── Code generation ───────────────────────────────────────────────────────────


def _py_repr(val: Any) -> str:
    """Recursively generate a Python constructor expression for a value."""
    if isinstance(val, Color):
        if val.a != 255:
            return f"Color.from_hex({val.hex!r}, alpha={val.a})"
        return f"Color.from_hex({val.hex!r})"
    if isinstance(val, BaseModel):
        cls = type(val).__name__
        pairs: list[str] = []
        for name, field_info in type(val).model_fields.items():
            if name == "kind":
                continue
            v = getattr(val, name)
            if v == field_info.default:
                continue
            pairs.append(f"{name}={_py_repr(v)}")
        return f"{cls}({', '.join(pairs)})"
    if isinstance(val, list):
        return f"[{', '.join(_py_repr(i) for i in val)}]"
    if isinstance(val, dict):
        items = ", ".join(f"{_py_repr(k)}: {_py_repr(v)}" for k, v in val.items())
        return f"{{{items}}}"
    if isinstance(val, Path):
        return f"Path({str(val)!r})"
    return repr(val)


def _collect_classes(val: Any) -> set[str]:
    """Collect model and Color class names referenced in val."""
    names: set[str] = set()
    if isinstance(val, Color):
        return {"Color"}
    if isinstance(val, BaseModel):
        names.add(type(val).__name__)
        for field_name in type(val).model_fields:
            if field_name == "kind":
                continue
            names |= _collect_classes(getattr(val, field_name))
    elif isinstance(val, list):
        for item in val:
            names |= _collect_classes(item)
    return names


def _source_lines(source: str) -> list[str]:
    """Return source= assignment lines, splitting strings over 88 chars."""
    single = f"    datasource={source!r},"
    if len(single) <= 88:
        return [single]
    if "\n" in source:
        parts = source.split("\n")
        chunks = []
        for i, part in enumerate(parts):
            val = part + "\n" if i < len(parts) - 1 else part
            if val:
                chunks.append(repr(val))
        return [
            "    datasource=(",
            *[f"        {c}" for c in chunks],
            "    ),",
        ]
    max_chunk = 78  # 88 - 8 spaces indent - 2 quotes
    parts = [source[i : i + max_chunk] for i in range(0, len(source), max_chunk)]
    return [
        "    datasource=(",
        *[f"        {p!r}" for p in parts],
        "    ),",
    ]


def _write_layer_py(
    layer: Layer,
    layers_dir: Path,
    var_name: str | None = None,
    skip_existing: bool = True,
) -> bool:
    """Write layers/{var_name}.py. Returns True if written, False if skipped."""
    var = var_name if var_name is not None else layer.id
    out_path = layers_dir / f"{var}.py"
    if skip_existing and out_path.exists():
        return False

    model_names: set[str] = {"Layer"}
    if layer.renderer is not None:
        model_names |= _collect_classes(layer.renderer)
    imports = ", ".join(sorted(model_names - {"Color"}))
    source_stem = Path(layer.datasource.split("|")[0]).name if layer.datasource else ""
    docstring = f'"""{layer.name} — {layer.type} layer'
    if source_stem:
        docstring += f" from {source_stem}"
    docstring += '."""'
    lines = [
        docstring,
        "",
        "from pathlib import Path",
        "",
    ]
    if "Color" in model_names:
        lines += ["from alidade.color import Color", ""]
    lines += [
        f"from alidade.models import {imports}",
        "",
    ]

    renderer_var: str | None = None
    if isinstance(layer.renderer, RuleRenderer):
        renderer_var = "_renderer"
        lines += [f"_renderer = {_py_repr(layer.renderer)}", ""]

    style = f"Path({str(layer.style_xml)!r})" if layer.style_xml else "None"
    layer_lines = [
        f"{var} = Layer(",
        f"    id={layer.id!r},",
        f"    name={layer.name!r},",
        f"    type={layer.type!r},",
        *_source_lines(layer.datasource),
        f"    provider={layer.provider!r},",
        f"    crs={layer.crs!r},",
        f"    visible={layer.visible!r},",
        f"    style_xml={style},",
    ]
    if layer.renderer is not None:
        renderer_repr = renderer_var if renderer_var else _py_repr(layer.renderer)
        layer_lines.append(f"    renderer={renderer_repr},")
    layer_lines.append(")")
    lines += layer_lines + [""]

    out_path.write_text("\n".join(lines))
    return True


def _write_main_py(spec: Map, human_ids: list[str], project_dir: Path) -> None:
    """Write slim main.py that imports from layers/ and assembles Map."""
    import_lines = [f"from .layers.{hid} import {hid}" for hid in human_ids]
    model_import = (
        "from alidade.models import Extent, Map"
        if spec.extent
        else "from alidade.models import Map"
    )
    if spec.extent:
        e = spec.extent
        extent_lines = [
            "    extent=Extent(",
            f"        xmin={e.xmin!r},",
            f"        ymin={e.ymin!r},",
            f"        xmax={e.xmax!r},",
            f"        ymax={e.ymax!r},",
            f"        crs={e.crs!r},",
            "    ),",
        ]
    else:
        extent_lines = ["    extent=None,"]
    lines = [
        "from pathlib import Path",
        "",
        model_import,
        "",
        *import_lines,
        "",
        "spec = Map(",
        f"    title={spec.title!r},",
        f"    crs={spec.crs!r},",
        *extent_lines,
        "    layers=[",
        *[f"        {hid}," for hid in human_ids],
        "    ],",
        ")",
        "",
    ]
    (project_dir / "main.py").write_text("\n".join(lines))


# ── Main ──────────────────────────────────────────────────────────────────────


def _parse_layers(
    root: ET.Element, qgz_dir: Path, project_dir: Path
) -> list[tuple[str, Layer]]:
    """Parse maplayers in tree order, write style XMLs, return (hid, Layer) pairs."""
    tree_layers: list[tuple[str, str]] = [
        (ltl.get("id", ""), ltl.get("name", ""))
        for ltl in root.findall(".//layer-tree-layer")
        if ltl.get("id")
    ]
    visibility: dict[str, bool] = {
        ltl.get("id", ""): ltl.get("checked") == "Qt::Checked"
        for ltl in root.findall(".//layer-tree-layer")
    }
    maplayers: dict[str, ET.Element] = {
        id_: ml
        for ml in root.findall(".//maplayer")
        if (id_ := ml.findtext("id")) is not None
    }
    # Fallback index for layers whose tree id doesn't match the maplayer <id>.
    maplayers_by_name: dict[str, ET.Element] = {
        name: ml
        for ml in root.findall(".//maplayer")
        if (name := ml.findtext("layername")) is not None
    }

    styles_dir = project_dir / "styles"
    styles_dir.mkdir(parents=True, exist_ok=True)
    layers_dir = project_dir / "layers"
    name_to_info = _existing_layer_info(layers_dir)

    used_vars: set[str] = set()
    pairs: list[tuple[str, Layer]] = []

    for lid, tree_name in tree_layers:
        ml = maplayers.get(lid) or maplayers_by_name.get(tree_name)
        if ml is None:
            continue

        src_raw = ml.findtext("datasource") or ""
        source = _resolve_source(src_raw, qgz_dir)
        provider = ml.findtext("provider") or "ogr"
        crs = _authid(ml.find(".//srs/spatialrefsys"))
        layer_name = ml.findtext("layername") or lid
        qgis_id = ml.findtext("id") or lid

        if layer_name in name_to_info:
            # Existing layer: preserve var name and stored id.
            hid, layer_id = name_to_info[layer_name]
        else:
            # New layer: human-readable var name, QGIS UUID as layer id.
            hid = _human_id(layer_name, source, used_vars)
            layer_id = qgis_id
        used_vars.add(hid)

        style_path = styles_dir / f"{hid}.xml"
        style_path.write_text(ET.tostring(ml, encoding="unicode"))

        pairs.append(
            (
                hid,
                Layer(
                    id=layer_id,
                    name=layer_name,
                    type=_layer_type(ml),
                    datasource=source,
                    provider=provider,
                    crs=crs,
                    visible=visibility.get(lid, True),
                    style_xml=Path(f"styles/{hid}.xml"),
                    renderer=_parse_renderer(ml),
                ),
            )
        )

    return pairs


def _save_base_qgs(root: ET.Element, path: Path) -> None:
    """Write a stripped copy of root to path with no layers, tree, or legend entries."""
    base = copy.deepcopy(root)

    pl = base.find("projectlayers")
    if pl is not None:
        for child in list(pl):
            pl.remove(child)

    ltg = base.find("layer-tree-group")
    if ltg is not None:
        for child in list(ltg):
            if child.tag in ("layer-tree-layer", "custom-order"):
                ltg.remove(child)

    legend = base.find("legend")
    if legend is not None:
        for child in list(legend):
            if child.tag == "legendlayer":
                legend.remove(child)

    lo = base.find("layerorder")
    if lo is not None:
        for child in list(lo):
            lo.remove(child)

    path.write_text(
        "<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>\n"
        + ET.tostring(base, encoding="unicode")
    )


# ── Project file discovery ────────────────────────────────────────────────────


def _find_project_file(directory: Path) -> Path:
    """Return the single .qgz or .qgs project file found directly under directory."""
    for ext in ("qgz", "qgs"):
        matches = list(directory.glob(f"*.{ext}"))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise SystemExit(
                f"Multiple .{ext} files found under {directory}; be more specific"
            )
    raise SystemExit(f"No .qgs or .qgz file found under {directory}")


def _load_xml(project_file: Path) -> bytes:
    """Return raw .qgs XML bytes from a plain .qgs file or a .qgz archive."""
    if project_file.suffix == ".qgz":
        with zipfile.ZipFile(project_file) as z:
            qgs_names = [n for n in z.namelist() if n.endswith(".qgs")]
            if not qgs_names:
                raise SystemExit(f"No .qgs entry found in {project_file}")
            return z.read(qgs_names[0])
    return project_file.read_bytes()


# ── Terminal summary ──────────────────────────────────────────────────────────


def _print_summary(spec: Map, pairs: list[tuple[str, Layer]]) -> None:
    """Print a human-readable summary of the parsed map to stdout."""
    print()
    print(f"Map     : {spec.title!r}")
    print(f"CRS     : {spec.crs}")
    if spec.extent:
        e = spec.extent
        print(f"Extent  : ({e.xmin}, {e.ymin}) to ({e.xmax}, {e.ymax})")
    print(f"Layers  ({len(pairs)}):")
    for hid, layer in pairs:
        vis = "show" if layer.visible else "hide"
        rtype = f"  [{type(layer.renderer).__name__}]" if layer.renderer else ""
        print(f"  {vis}  [{layer.type:6}]  {layer.name!r} -> {hid}{rtype}")


# ── Main ──────────────────────────────────────────────────────────────────────


def dump(project_file: Path, project_dir: Path, force_layer: str | None = None) -> None:
    """Parse a QGIS project file and write layers/*.py and main.py to project_dir."""
    project_file = project_file.resolve()
    project_dir = project_dir.resolve()
    qgz_dir = project_file.parent

    xml_bytes = _load_xml(project_file)
    root = ET.fromstring(xml_bytes)
    pairs = _parse_layers(root, qgz_dir, project_dir)

    _save_base_qgs(root, project_dir / "styles" / "base.qgs")
    print(f"Wrote {project_dir / 'styles' / 'base.qgs'}")

    layers_dir = project_dir / "layers"
    layers_dir.mkdir(exist_ok=True)

    human_ids = [hid for hid, _ in pairs]
    for hid, layer in pairs:
        skip = force_layer != hid
        written = _write_layer_py(layer, layers_dir, var_name=hid, skip_existing=skip)
        action = "wrote" if written else "skipped (exists; use --force to overwrite)"
        renderer_tag = f" [{type(layer.renderer).__name__}]" if layer.renderer else ""
        print(f"  [{layer.type}] {layer.name!r}{renderer_tag} -> {hid}: {action}")

    title = root.findtext("title") or ""
    project_crs = _authid(root.find("projectCrs/spatialrefsys")) or ""
    extent: Extent | None = None
    for canvas in root.findall("mapcanvas"):
        if canvas.get("name") == "theMapCanvas":
            ext = canvas.find("extent")
            if ext is not None:
                try:
                    extent = Extent(
                        xmin=float(ext.findtext("xmin") or ""),
                        ymin=float(ext.findtext("ymin") or ""),
                        xmax=float(ext.findtext("xmax") or ""),
                        ymax=float(ext.findtext("ymax") or ""),
                        crs=project_crs,
                    )
                except (TypeError, ValueError):
                    pass
            break

    spec = Map(
        title=title,
        crs=project_crs,
        extent=extent,
        layers=[layer for _, layer in pairs],
    )
    _write_main_py(spec, human_ids, project_dir)
    print(f"Wrote {project_dir / 'main.py'}")

    _print_summary(spec, pairs)


def main() -> None:
    parser = argparse.ArgumentParser(description="Dump map layers.")
    parser.add_argument("map_dir", help="Path to map directory")
    parser.add_argument(
        "--force", metavar="LAYER_ID", help="Force re-fetch of a specific layer"
    )
    args = parser.parse_args()
    project_dir = Path(args.map_dir)
    project_file = _find_project_file(project_dir)
    dump(project_file, project_dir, force_layer=args.force)


if __name__ == "__main__":
    main()
