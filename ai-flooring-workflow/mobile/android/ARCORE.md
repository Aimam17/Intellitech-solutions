# Android capture (ARCore)

The overview notes that ARCore Depth gives motion-based depth on supported Android devices and that capability
varies by device. The MVP therefore treats Android capture as:

1. **Photos for the visualizer** (any device): the web app's file input with `capture="environment"` already works.
2. **Point clouds where Depth is supported:** use ARCore's Depth API and raw depth images to accumulate points while
   the user walks the room, keep points with high confidence, and export an ASCII or binary little-endian PLY with
   `x y z` in metres, y up. Upload it as kind `point_cloud`; the server fits the floor plane with RANSAC and traces
   the outline (`floorflow/services/measurement.py`). Results are "scanned", to be verified on site.
3. **Plans and tape measurements** everywhere else.

Check `Session.isDepthModeSupported(Config.DepthMode.AUTOMATIC)` before offering a scan, and say clearly in the app
that the scan is a starting point. Do not present Android scans as final measurements.
