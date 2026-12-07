"""Tests for render_map.py: verify _build_figure populates Figure correctly."""

from matplotlib_scalebar.scalebar import ScaleBar

from alidade.color import Color
from alidade.models import Layer, SimpleMarker, SingleSymbol, Symbol
from alidade.render_map import _build_figure


def _rgba_close(actual, expected_rgba, tol=0.01):
    """True if actual RGBA (0-1 floats) is close to expected_rgba."""
    return all(abs(a - e) < tol for a, e in zip(actual[:4], expected_rgba))


def test_build_figure_simple_fill(make_map, simple_fill_layer):
    spec = make_map([simple_fill_layer])
    fig, ax = _build_figure(spec)
    assert len(fig.get_axes()) == 1
    assert ax.get_title() == spec.title
    assert len(ax.collections) > 0
    expected = Color.from_hex("#ffffff").matplotlib_rgba
    fc = ax.collections[0].get_facecolor()
    assert len(fc) > 0
    assert _rgba_close(fc[0], expected)


def test_build_figure_simple_line(make_map, simple_line_layer):
    spec = make_map([simple_line_layer])
    _, ax = _build_figure(spec)
    assert len(ax.collections) > 0
    expected = Color.from_hex("#784828").matplotlib_rgba
    col = ax.collections[0]
    # geopandas may create PatchCollection or LineCollection for line geometry
    colors = col.get_edgecolor() if len(col.get_edgecolor()) else col.get_facecolor()
    assert len(colors) > 0
    assert _rgba_close(colors[0], expected)


def test_build_figure_rule_renderer(make_map, rule_renderer_layer):
    spec = make_map([rule_renderer_layer])
    _, ax = _build_figure(spec)
    assert len(ax.collections) >= 1
    legend = ax.get_legend()
    assert legend is not None
    labels = [t.get_text() for t in legend.get_texts()]
    assert "Best" in labels
    assert "Better" in labels
    assert "Good" in labels


def test_build_figure_graduated_renderer(make_map, graduated_layer):
    spec = make_map([graduated_layer])
    _, ax = _build_figure(spec)
    assert len(ax.collections) >= 1
    legend = ax.get_legend()
    assert legend is not None
    labels = [t.get_text() for t in legend.get_texts()]
    assert "Low" in labels
    assert "Medium" in labels
    assert "High" in labels


def test_build_figure_marker_shape_and_outline(make_map):
    outline = Color.from_hex("#202020")
    layer = Layer(
        id="square_markers",
        name="Staging",
        type="vector",
        datasource="staging_ranked.geojson",
        geometry_type="Point",
        crs="EPSG:4326",
        renderer=SingleSymbol(
            symbol=Symbol(
                type="marker",
                layers=[
                    SimpleMarker(
                        name="square",
                        color=Color.from_hex("#b400ff"),
                        outline_color=outline,
                        outline_width=0.4,
                    )
                ],
            )
        ),
    )
    _, ax = _build_figure(make_map([layer]))
    points = ax.collections[0]
    assert _rgba_close(points.get_edgecolor()[0], outline.matplotlib_rgba)
    assert points.get_linewidths()[0] > 0
    (handle,) = ax.get_legend().legend_handles
    assert handle.get_marker() == "s"
    assert handle.get_label() == "Staging"
    assert _rgba_close(handle.get_markeredgecolor(), outline.matplotlib_rgba)


def test_build_figure_scale_bar_and_north_arrow(make_map, simple_fill_layer):
    spec = make_map([simple_fill_layer])
    _, ax = _build_figure(spec)
    assert not any(isinstance(a, ScaleBar) for a in ax.artists)
    assert not any(t.get_text() == "N" for t in ax.texts)
    spec.scale_bar = True
    spec.north_arrow = True
    _, ax = _build_figure(spec)
    assert any(isinstance(a, ScaleBar) for a in ax.artists)
    assert any(t.get_text() == "N" for t in ax.texts)


def test_build_figure_north_arrow_loc(make_map, simple_fill_layer):
    spec = make_map([simple_fill_layer])
    spec.north_arrow = True
    _, ax = _build_figure(spec)
    (arrow,) = [t for t in ax.texts if t.get_text() == "N"]
    assert arrow.xy == (0.95, 0.95)
    spec.north_arrow_loc = "lower left"
    _, ax = _build_figure(spec)
    (arrow,) = [t for t in ax.texts if t.get_text() == "N"]
    assert arrow.xy == (0.05, 0.12)
    assert arrow.xyann == (0, -15)  # points below the tip


def test_build_figure_legend_loc(make_map, graduated_layer):
    spec = make_map([graduated_layer])
    _, ax = _build_figure(spec)
    assert ax.get_legend()._loc == 2  # matplotlib code for "upper left"
    spec.legend_loc = "lower right"
    _, ax = _build_figure(spec)
    assert ax.get_legend()._loc == 4  # matplotlib code for "lower right"


def test_build_figure_multiband_raster(multiband_map):
    _, ax = _build_figure(multiband_map)
    assert len(ax.images) == 1
    rgba = ax.images[0].get_array()
    assert rgba.shape == (4, 4, 4)
    assert rgba[0, 0, 3] == 0.0  # nodata pixel is transparent
    assert rgba[3, 3].tolist() == [1.0, 1.0, 1.0, 1.0]  # band maxima → white


def test_build_figure_paletted_raster(make_map, paletted_layer):
    spec = make_map([paletted_layer])
    _, ax = _build_figure(spec)
    assert len(ax.images) > 0
    legend = ax.get_legend()
    assert legend is not None
    labels = [t.get_text() for t in legend.get_texts()]
    assert any("gentle" in lbl.lower() for lbl in labels)
