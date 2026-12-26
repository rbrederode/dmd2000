# Plot a Galactic SNR distribution

`src/obs/dist_map.py` draws a Mollweide map of signal-to-noise ratio (SNR)
from a CSV file. It runs independently of the web app and needs only NumPy
and Matplotlib. Run the examples from the repository root with the DMD
Python environment active.

## Quick start

Open an interactive map with black dots at the measured positions.

```bash
python src/obs/dist_map.py --csv distribution.csv
```

Save a PNG without dots using 15° diamond cells and the web viewer's
default logarithmic colour scale.

```bash
python src/obs/dist_map.py --csv distribution.csv \
    --l-step 15 --b-step 15 --cell-shape diamond \
    --stretch log --hide-pointings \
    --output maps/distribution.png
```

Omit `--output` to view the same map interactively. The `--hide-pointings`
flag affects only the black dots. All usable measurements still contribute
equally to the arithmetic mean SNR in their cell. Empty cells remain white.

## Prepare the input CSV

Supply Galactic longitude and latitude in degrees and SNR as a linear ratio.
For example, save these lines as `distribution.csv`.

```csv
long,lat,snr
355,30,18.57
355,30,12.43
0,25,7.25
```

The two measurements at the first position give a cell mean of 15.5.
Longitude wraps at 360°. Latitude must be between −90° and +90°.
Blank and non-finite SNR values are skipped. Headers are case-insensitive.

For a CSV from [OPT's SNR Distribution view](opt.md#snr-distribution),
work on a copy. Rename **one** of `frequency_snr` or `velocity_snr` to
`snr` to choose the quantity to plot. The utility recognises
`galactic_longitude_deg` and `galactic_latitude_deg` directly and ignores
extra columns.

## Command-line options

| Option | Behaviour |
| --- | --- |
| `--csv PATH` | Required input CSV. |
| `--l-step DEGREES` | Cell width, default 5°. Must be positive and divide 360° exactly. |
| `--b-step DEGREES` | Cell height, default 5°. Must be positive and divide 180° exactly. |
| `--cell-shape SHAPE` | Choose `rectangle` (default) or `diamond`. |
| `--hide-pointings` | Hide the measurement dots. Omit to show them. |
| `--stretch SCALE` | Choose `linear` (default), `asinh` or `log`. Log uses log(1 + SNR) so zero is valid. |
| `--snr-max VALUE` | Set a positive upper colour limit. Use the same value and stretch across maps for comparison. |
| `--output PATH` | Save the plot at 150 dpi and create missing parent directories. Use a `.png` extension for PNG output. |
| `--help` | Print usage and exit. |

The colour scale starts at zero. With no explicit maximum, the utility uses
the largest cell mean for fewer than 30 populated cells and the 99th
percentile of cell means otherwise. If that limit is zero or negative, it
uses 1. Colour scaling leaves the underlying cell means unchanged.
